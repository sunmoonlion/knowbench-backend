"""Read the original event and the matching native patch, never the current file."""

from uuid import uuid4

from sqlalchemy import text
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db
from test_workbench_routes import make_client as make_client

from app.application.workbench.file_versions import match_versions
from app.infrastructure.workbench.repository import WorkbenchRepository

HUNK = "@@ -1 +1 @@\n-original\n+revised\n"
OLD, NEW = "a" * 40, "b" * 40
PATCH = (
    f"diff --git a/notes.txt b/notes.txt\nindex {OLD}..{NEW}\n"
    f"--- a/notes.txt\n+++ b/notes.txt\n{HUNK}"
)


async def test_original_versions_are_private_and_bound_to_one_completed_change(
    db, make_client
):
    _, _, sid = await seed(db)
    _, _, other = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)

        async def event(kind, **payload):
            async with repo.transaction():
                return await repo.append_event(
                    session_id=sid,
                    kind=kind.split("/")[0],
                    event_type=kind,
                    payload={"threadId": "thread", **payload},
                )

        item = {
            "type": "fileChange",
            "status": "completed",
            "id": "change",
            "changes": [
                {
                    "path": "/home/u/research/proj/notes.txt",
                    "diff": HUNK,
                    "kind": {"type": "update", "move_path": None},
                }
            ],
        }
        changed = await event("item/completed", item=item, turnId="one")
        source = str(changed["id"])
        path = f"/api/workbench/sessions/{sid}/events/{source}/file-versions"
        await event("turn/diff/updated", turnId="one", threadId="other", diff=PATCH)
        await event("turn/diff/updated", turnId="two", diff=PATCH)
        async with make_client(OTHER) as peer:
            assert (await peer.get(path)).status_code == 404
        async with make_client(OWNER) as client:

            async def read():
                r = await client.get(path)
                assert r.status_code == 200 and "no-store" in r.headers["cache-control"]
                assert "notes.txt" not in r.text and "original" not in r.text
                return r.json()

            assert not (await read())["versions"]
            await event("turn/diff/updated", turnId="one", diff=PATCH)
            await event("turn/diff/updated", turnId="one", diff=PATCH)
            assert not (await read())["versions"]
            final = await event(
                "turn/completed", turn={"id": "one", "status": "completed"}
            )
            result = await read()
            assert result == {
                "session_id": sid,
                "source_id": source,
                "thread_id": "thread",
                "turn_id": "one",
                "versions": [{"index": 0, "before": OLD, "after": NEW}],
            }
            assert (await client.get(path.replace(sid, other))).status_code == 404
            for unknown in (str(uuid4()), str(final["id"])):
                assert (
                    await client.get(path.replace(source, unknown))
                ).status_code == 404
            await event("item/completed", item=item, turnId="one")
            assert not (await read())["versions"]
            async with repo.transaction():
                await s.execute(
                    text(
                        "UPDATE workbench_sessions SET archived_at=now() WHERE id=:sid"
                    ),
                    {"sid": sid},
                )
            assert (await client.get(path)).status_code == 404


def native(item=None, diffs=(PATCH,)):
    def row(offset, kind, **payload):
        return {
            "cursor": offset,
            "type": kind,
            "payload": {"threadId": "a", "turnId": "b", **payload},
        }

    return [
        row(
            1,
            "item/completed",
            item=item
            or {
                "type": "fileChange",
                "id": "i",
                "status": "completed",
                "changes": [
                    {
                        "path": "/proj/notes.txt",
                        "kind": {"type": "update"},
                        "diff": HUNK,
                    }
                ],
            },
        ),
        *(row(i, "turn/diff/updated", diff=diff) for i, diff in enumerate(diffs, 2)),
        row(10, "turn/completed", turn={"id": "b", "status": "completed"}),
    ]


def test_do_not_pick_an_intermediate_or_ambiguous_snapshot():
    def matched(rows):
        return match_versions(rows, "/proj", "a", "b")

    assert len(matched(native(diffs=(PATCH, PATCH)))) == 1
    for last in (
        "",
        PATCH.replace("revised", "other"),
        PATCH.replace(NEW, NEW[:8]),
        PATCH.replace(NEW, "d" * 40),
        PATCH + PATCH,
    ):
        assert not matched(native(diffs=(PATCH, last)))
    for change in (
        {"path": "/wrong/notes.txt"},
        {"diff": "@@ -2 +3 @@\n"},
        {"kind": {"type": "update", "move_path": "other"}},
    ):
        rows = native()
        rows[0]["payload"]["item"]["changes"][0].update(change)
        assert not matched(rows)
    rows = native()
    rows[1]["payload"]["turn_id"] = "neighbour"
    assert not matched(rows)
    rows = native()
    rows[0]["payload"]["item"]["changes"][0]["diff"] = HUNK.split("+revised")[0]
    rows[1]["payload"]["diff"] = PATCH.split("+revised")[0]
    assert not matched(rows)


def test_empty_side_requires_full_matching_blob_and_file_path():
    blob = "ce013625030ba8dba906f756967f9e9ca394464a"  # hello followed by LF
    empty = "0" * 40
    for add in (True, False):
        before, after = (empty, blob) if add else (blob, empty)
        left, right = (
            ("/dev/null", "b/notes.txt") if add else ("a/notes.txt", "/dev/null")
        )
        hunk = "@@ -0,0 +1 @@\n+hello\n" if add else "@@ -1 +0,0 @@\n-hello\n"
        patch = (
            f"diff --git a/notes.txt b/notes.txt\nindex {before}..{after}\n"
            f"--- {left}\n+++ {right}\n{hunk}"
        )
        item = {
            "type": "fileChange",
            "status": "completed",
            "id": "i",
            "changes": [
                {
                    "path": "C:\\proj\\notes.txt",
                    "kind": {"type": "add" if add else "delete"},
                    "diff": "hello\n",
                }
            ],
        }
        rows = native(item, (patch,))
        [entry] = match_versions(rows, "C:\\proj", "a", "b")
        assert (entry.before, entry.after) == ((None, blob) if add else (blob, None))
        item["changes"][0]["diff"] = "wrong\n"
        assert not match_versions(rows, "C:\\proj", "a", "b")
