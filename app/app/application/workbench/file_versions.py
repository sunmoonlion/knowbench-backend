"""Match native Git content ids to a single file change, never to a device receipt."""

from __future__ import annotations

import hashlib
import re
from collections import Counter

from pydantic import BaseModel

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.native_target import target_agrees


class ContentVersions(BaseModel):
    index: int
    before: str | None
    after: str | None


class FileVersions(BaseModel):
    session_id: str
    source_id: str
    thread_id: str | None
    turn_id: str | None
    versions: list[ContentVersions]


_INDEX = re.compile(r"index ([0-9a-f]{40})\.\.([0-9a-f]{40})(?: [0-7]{6})?")
_ZERO = "0" * 40


def _identifier(value: object) -> str | None:
    return (
        value
        if isinstance(value, str) and value.strip() and len(value) <= 128
        else None
    )


def _relative(path: object, root: str) -> str | None:
    if not isinstance(path, str) or not path or any(ord(c) < 32 for c in path):
        return None
    if "\\" in root:
        root, path = root.replace("\\", "/"), path.replace("\\", "/")
    prefix = root.rstrip("/") + "/"
    if not path.startswith(prefix):
        return None
    name = path[len(prefix) :]
    return None if any(part in ("", ".", "..") for part in name.split("/")) else name


def _blocks(diff: str):
    # Patch body lines begin with a context, insertion or deletion marker.
    for block in re.split(r"(?m)^diff --git ", diff)[1:]:
        head, sep, body = block.partition("\n@@ ")
        if not sep:
            continue
        lines = head.split("\n")
        if len(lines) < 4:
            continue
        match = _INDEX.fullmatch(lines[-3])
        if not match:
            continue
        before, after = match.groups()
        a, b = lines[-2:]
        if not a.startswith("--- ") or not b.startswith("+++ "):
            continue
        left, right = a[4:], b[4:]
        name = right[2:] if left == "/dev/null" else left[2:]
        if (
            not name
            or lines[0] != f"a/{name} b/{name}"
            or before == after
            or left != ("/dev/null" if before == _ZERO else "a/" + name)
            or right != ("/dev/null" if after == _ZERO else "b/" + name)
        ):
            continue
        yield name, (before, after, "@@ " + body)


_HUNK = re.compile(
    r"@@ -[0-9]+(?:,([0-9]{1,10}))? \+[0-9]+(?:,([0-9]{1,10}))? @@(?: .*)?"
)


def _complete(patch: str) -> bool:
    """Both sides of every native hunk must have the declared number of lines."""
    old = new = 0
    changed = False
    for line in patch.removesuffix("\n").split("\n"):
        if line.startswith("@@ "):
            match = _HUNK.fullmatch(line)
            if not match or old or new:
                return False
            old, new = (int(size or "1") for size in match.groups())
        elif line.startswith((" ", "+", "-")):
            old -= int(line[0] != "+")
            new -= int(line[0] != "-")
            changed |= line[0] != " "
        elif line != r"\ No newline at end of file":
            return False
    return changed and old == new == 0


def _same_change(change: dict, before: str, after: str, patch: str) -> bool:
    kind, body = change.get("kind"), change.get("diff")
    if (
        not isinstance(kind, dict)
        or not isinstance(body, str)
        or not _complete(patch)
        or kind.get("move_path") is not None
    ):
        return False
    if before != _ZERO and after != _ZERO:
        return kind.get("type") == "update" and body == patch
    # For add/delete the item contains the whole file rather than a unified hunk.
    data = body.encode()
    oid = hashlib.sha1(
        b"blob " + str(len(data)).encode() + b"\0" + data, usedforsecurity=False
    ).hexdigest()
    if before == _ZERO:
        return kind.get("type") == "add" and after == oid
    return kind.get("type") == "delete" and before == oid


def match_versions(
    rows: list[dict], root: str, thread: str, turn: str
) -> list[ContentVersions]:
    """A turn diff is cumulative. Never assign it to two writes to the same file."""
    if not root or not rows or len(rows) > 128:
        return []
    final = []
    paths = Counter()
    items = set()
    latest = set()
    patches: dict[str, set[tuple[str, str, str]]] = {}
    for row in rows:
        p = row["payload"]
        if not target_agrees(p, thread_id=thread, turn_id=turn):
            return []
        if row["type"] == "turn/completed":
            state = p.get("turn")
            if (
                not isinstance(state, dict)
                or state.get("id") != turn
                or state.get("status") != "completed"
                or state.get("error") is not None
            ):
                return []
            final.append(row["cursor"])
        elif row["type"] == "turn/diff/updated":
            diff = p.get("diff")
            if not isinstance(diff, str):
                return []
            # Every update is a complete turn snapshot. An empty final
            # snapshot supersedes an earlier change that was undone.
            latest.clear()
            for name, block in _blocks(diff):
                if name in latest:
                    return []
                latest.add(name)
                patches.setdefault(name, set()).add(block)
        else:
            item = p["item"]
            edits = item.get("changes")
            if (
                not _identifier(item.get("id"))
                or item["id"] in items
                or item.get("status") != "completed"
                or not isinstance(edits, list)
            ):
                return []
            items.add(item["id"])
            for edit in edits:
                if not isinstance(edit, dict):
                    return []
                name = _relative(edit.get("path"), root)
                if name is None:
                    return []
                paths[name] += 1
    if len(final) != 1 or final[0] != max(row["cursor"] for row in rows):
        return []
    result = []
    for index, edit in enumerate(rows[0]["payload"]["item"]["changes"]):
        name = _relative(edit["path"], root)
        if (
            not name
            or name not in latest
            or paths[name] != 1
            or len(patches.get(name, ())) != 1
        ):
            continue
        [(before, after, body)] = patches[name]
        if _same_change(edit, before, after, body):
            result.append(
                ContentVersions(
                    index=index,
                    before=None if before == _ZERO else before,
                    after=None if after == _ZERO else after,
                )
            )
    return result


async def read_file_versions(
    repo: WorkbenchStore, sid: str, source: str, owner: str
) -> FileVersions:
    view, _ = await inspect_file_versions(repo, sid, source, owner)
    return view


async def inspect_file_versions(
    repo: WorkbenchStore, sid: str, source: str, owner: str
) -> tuple[FileVersions, dict]:
    session = await repo.get_session(sid, owner_actor_id=owner, visible_only=True)
    if session.get("archived_at") is not None:
        raise NotFound("File change unavailable")
    stamp = await repo.browser_event_scope(sid, owner_actor_id=owner)
    rows = await repo.file_version_events(sid, source)
    if not rows or rows[0]["id"] != source:
        raise NotFound("File change unavailable")
    first = rows[0]["payload"]
    thread, turn = _identifier(first.get("threadId")), _identifier(first.get("turnId"))
    versions = (
        match_versions(rows, session.get("project_root") or "", thread, turn)
        if thread and turn
        else []
    )
    if stamp != await repo.browser_event_scope(sid, owner_actor_id=owner):
        raise StaleStateVersion("Conversation access changed")
    return FileVersions(
        session_id=sid,
        source_id=source,
        thread_id=thread,
        turn_id=turn,
        versions=versions,
    ), rows[0]
