"""Migration never authorizes a model or edits a confirmed receipt."""

import runpy
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_workbench_ledger_db import OWNER, handover, seed
from test_workbench_ledger_db import db as db

from app.application.workbench.formal_expert_preparation import PREPARATION
from app.application.workbench.ledger import Ledger
from app.domain.workbench.ordinary_expert import CONFIRMED
from app.infrastructure.workbench.repository import WorkbenchRepository

FILE = (
    Path(__file__).parents[1] / "alembic/versions/20261218_0107_preparation_models.py"
)


def migrate(connection, direction):
    with Operations.context(MigrationContext.configure(connection)):
        runpy.run_path(str(FILE))[direction]()


async def test_preserves_original_drafts_and_only_revises_editable_preparations(db):
    drafts = []
    for i in range(2):
        _, _, sid = await seed(db, kind="expert", root=f"/home/u/research/prep{i}")
        async with db() as session:
            repo = WorkbenchRepository(session)
            task = (
                await Ledger(repo).handover(
                    handover(sid, key=f"prep-000{i}"), owner_actor_id=OWNER
                )
            )["task_id"]
            async with repo.transaction():
                await session.execute(
                    text(
                        "update workbench_tasks set profile_id='FIND_EXPERT',profile_version='5',state='SUCCEEDED' where id=:id"
                    ),
                    dict(id=task),
                )
                base = dict(session_id=sid, task_id=task, kind="task")
                for n in (1, 2):
                    await repo.append_event(
                        **base,
                        event_type=PREPARATION,
                        payload={
                            "revision": n,
                            "bindings": {
                                "budget": {"limit": "1.00"},
                                "values": {"question": n},
                            },
                        },
                    )
                if i:
                    await repo.append_event(
                        **base, event_type=CONFIRMED, payload={"revision": 2}
                    )
                drafts.append((base, await repo.list_events(session_id=sid)))
    async with db.begin() as session:
        repo = WorkbenchRepository(session)
        connection = await session.connection()
        for direction in ("upgrade", "downgrade", "upgrade"):
            await connection.run_sync(migrate, direction)
        for i, (base, before) in enumerate(drafts):
            after = await repo.list_events(session_id=base["session_id"])
            assert after[: len(before)] == before
            assert len(after) == len(before) + (0 if i else 1)
        base = drafts[0][0]
        saved = await repo.latest_task_payload(base["task_id"], PREPARATION)
        assert saved == {
            "revision": 3,
            "bindings": {
                "budget": {"limit": "1.00"},
                "values": {"question": 2},
                "model_choices": {},
            },
        }
        saved["revision"] = 4
        saved["bindings"]["model_choices"]["reviewer"] = {"model": "explicit"}
        await repo.append_event(**base, event_type=PREPARATION, payload=saved)
        with pytest.raises(DBAPIError, match="Resolve active task model selections"):
            async with session.begin_nested():
                await connection.run_sync(migrate, "downgrade")
