"""Derive a single native prompt from the pinned protocol and its own events."""

import hashlib
import json
import re
from typing import Any

from app.domain.workbench.native_permissions import inside
from app.domain.workbench.native_target import target_agrees
from app.domain.workbench.projects import command_link_ready

COMMAND = "item/commandExecution/requestApproval"
FILE = "item/fileChange/requestApproval"
_LABELS = {"accept": "允许本次", "decline": "拒绝本次", "cancel": "停止本轮"}


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\x00" not in value


def proposals(rows: list[dict], params: dict, root: str | None) -> list[dict] | None:
    """A patch update replaces the proposal. Never combine two items or two bases."""
    if (
        not rows
        or len(rows) > 64
        or not all(_text(params.get(k)) for k in ("itemId", "threadId", "turnId"))
    ):
        return None
    changes = None
    for i, row in enumerate(rows):
        p = row["payload"]
        if (
            p.get("threadId") != params["threadId"]
            or p.get("turnId") != params["turnId"]
            or not target_agrees(
                p, thread_id=params["threadId"], turn_id=params["turnId"]
            )
        ):
            return None
        if i == 0:
            item = p.get("item")
            if (
                row["type"] != "item/started"
                or not isinstance(item, dict)
                or item.get("type") != "fileChange"
                or item.get("status") != "inProgress"
                or item.get("id") != params["itemId"]
            ):
                return None
            changes = item.get("changes")
        elif (
            row["type"] == "item/fileChange/patchUpdated"
            and p.get("itemId") == params["itemId"]
        ):
            changes = p.get("changes")
        else:
            return None
    if not isinstance(changes, list) or not changes:
        return None
    edits = []
    targets = set()
    for change in changes:
        if not isinstance(change, dict):
            return None
        name, kind, diff = change.get("path"), change.get("kind"), change.get("diff")
        if not isinstance(kind, dict) or kind.get("type") not in (
            "add",
            "update",
            "delete",
        ):
            return None
        moved = kind.get("move_path", kind.get("movePath"))
        if (
            not _text(diff)
            or set(kind) - {"type", "move_path", "movePath"}
            or ("move_path" in kind and "movePath" in kind)
            or (moved is not None and kind["type"] != "update")
        ):
            return None
        for target in [name, moved] if moved is not None else [name]:
            if not inside(target, root) or target == root or target in targets:
                return None
            targets.add(target)
        edits.append(
            {"path": name, "type": kind["type"], "move_path": moved, "diff": diff}
        )
    return edits


def choices(
    method: str,
    params: dict,
    *,
    root: str | None,
    environment: str,
    changes: list[dict] | None = None,
) -> list[dict[str, Any]]:
    # 0.170.0 provides availableDecisions for command prompts. File approvals
    # have a fixed protocol enum and no such field. Do not expose session cache
    # grants or policy amendments as one-time or task-scoped permissions.
    if method not in (COMMAND, FILE):
        return []
    offered = params.get(
        "availableDecisions", list(_LABELS) if method == FILE else None
    )
    if not isinstance(offered, list):
        return []
    complete = all(_text(params.get(k)) for k in ("threadId", "turnId", "itemId"))
    if method == COMMAND:
        complete = complete and (
            _text(params.get("command"))
            and inside(params.get("cwd"), root)
            and params.get("environmentId") == environment
            and _text(environment)
            and params.get("kind", "command") == "command"
            and params.get("additionalPermissions") is None
            and params.get("networkApprovalContext") is None
        )
    else:
        complete = (
            complete
            and bool(changes)
            and (
                params.get("environmentId") is None
                or params["environmentId"] == environment
            )
            and params.get("grant_root") is None
            and params.get("additionalPermissions") is None
            and params.get("networkApprovalContext") is None
            and (params.get("grantRoot") is None or inside(params["grantRoot"], root))
        )
    valid = dict.fromkeys(
        value for value in offered if isinstance(value, str) and value in _LABELS
    )
    return [
        {"id": key, "label": _LABELS[key]}
        for key in valid
        if key != "accept" or complete
    ]


def digest(value: dict) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def repeatable_operation(summary: dict, root: str) -> dict | None:
    """One exact argv and cwd, or an exact set of file operations. Never a prefix."""
    if summary.get("method") == COMMAND:
        command = summary.get("command")
        cwd = summary.get("cwd")
        if not isinstance(command, str) or not _text(command) or not inside(cwd, root):
            return None
        # Shell expressions and arbitrary program arguments do not determine
        # a stable resource. Offer persistence only for a single literal path.
        match = re.fullmatch(
            r"(?:/usr/bin/|/bin/)?(?:touch|mkdir|stat|wc -l) (?:-- )?(/[a-zA-Z0-9_./-]+)",
            command,
        )
        if not match or not inside(match[1], root) or match[1] == root:
            return None
        return {"command": command, "cwd": cwd}
    if summary.get("method") != FILE or summary.get("grantRoot") is not None:
        return None
    changes = summary.get("changes")
    if not changes or len(changes) > 64:
        return None
    files = []
    for change in changes:
        if (
            change.get("move_path") is not None
            or not inside(change.get("path"), root)
            or change["path"] == root
            or change.get("type") not in ("update", "add", "delete")
        ):
            return None
        files.append({"path": change["path"], "type": change["type"]})
    return {"files": sorted(files, key=lambda x: x["path"])}


def task_scope(session, task, attempt, env, summary, step) -> dict | None:
    root = session.get("project_root")
    if (
        not task
        or not step
        or not session.get("agent_target")
        or session["wheel"] != "runtime"
        or session.get("archived_at")
        or session.get("origin") == "knowlab-test"
        or str(session["active_task_id"]) != str(task["id"])
        or str(session["id"]) != str(task["session_id"])
        or task["state"] not in ("RUNNING", "WAITING", "QUEUED")
        or task.get("cancel_requested_at")
        or task["owner_actor_id"] != session["owner_actor_id"]
        or task.get("environment_id") != session["environment_id"]
        or task.get("project_root") != root
        or not root
        or not command_link_ready(env)
        or env["owner_actor_id"] != session["owner_actor_id"]
        or env["id"] != session["environment_id"]
        or not any(inside(root, base) for base in env["roots"])
        or (env.get("ceiling") or {}).get("sandbox")
        not in ("workspace-write", "danger-full-access")
        or not attempt
        or attempt["status"] != "RUNNING"
        or attempt["id"] != task["active_attempt_id"]
        or attempt["task_id"] != task["id"]
        or attempt["step_id"] != step.step_id
        or attempt.get("ended_at")
        or session.get("thread_id") != summary["threadId"]
        or attempt.get("thread_id") != summary["threadId"]
        or (attempt.get("refs") or {}).get("runtime_turn_id") != summary["turnId"]
    ):
        return None
    operation = repeatable_operation(summary, root)
    if operation is None:
        return None
    fields = {
        "task_id": str(task["id"]),
        "session_id": str(session["id"]),
        "attempt_id": str(attempt["id"]),
        "step_id": step.step_id,
        "step_title": step.title,
        "step_version": str(attempt["step_version"]),
        "step_number": int(task["current_step"]) + 1,
        "task_title": session.get("title") or task["profile_id"],
        "actor": session["agent_target"],
        "role": str(attempt["role"]),
        "environment_id": str(env["id"]),
        "environment_name": env["name"],
        "root": root,
        "operation": operation,
        "binding": digest(
            {
                "owner": str(session["owner_actor_id"]),
                "device": env["device_id"],
                "host": env.get("host"),
                "ceiling": env.get("ceiling"),
                "roots": env["roots"],
                "thread": summary["threadId"],
                "sandbox": str(session["sandbox_id"]),
                "project": str(session.get("project_id")),
                "environment": summary.get("environmentId"),
                "agent_version": env.get("agent_version"),
                "codex_version": env.get("codex_version"),
                "plan": task.get("accepted_plan_version"),
                "workflow": task.get("workflow_version"),
                "policy": task.get("execution_policy"),
                "pack": task.get("pack_digest"),
            }
        ),
    }
    return {**fields, "digest": digest(fields)}


def business_subject(subject: dict) -> bool:
    return (
        subject.get("approval_kind") == "business"
        and _text(subject.get("capability_call_id"))
        and subject.get("request_id") is None
        and subject.get("native_binding") is None
    )


def approval_options(interaction: dict) -> list[dict]:
    """Expose only choices that the original issuer can execute."""
    prompt = interaction.get("prompt") or {}
    subject = prompt.get("subject") or {}
    if not interaction.get("subject_digest"):
        return []
    if business_subject(subject):
        field, other, allowed = (
            "value",
            "id",
            ("accept", "accept_read_scope", "decline"),
        )
    elif (
        subject.get("approval_kind") == "codex"
        and subject.get("capability_call_id") is None
        and _text(subject.get("request_id"))
        and _text(subject.get("native_binding"))
        and interaction["subject_digest"] == digest(prompt)
    ):
        field, other, allowed = "id", "value", tuple(_LABELS)
    else:
        return []
    return [
        item
        for item in prompt.get("options") or ()
        if isinstance(item, dict) and other not in item and item.get(field) in allowed
    ]


def visible_prompt(interaction: dict) -> dict:
    prompt = interaction.get("prompt") or {}
    if interaction.get("kind") != "tool_approval":
        return prompt
    return {**prompt, "options": approval_options(interaction)}
