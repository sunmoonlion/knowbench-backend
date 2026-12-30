"""Exercise the pre-consolidation schema, then guard both engine evidence owners."""

from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_calls_db import later_migrations, migration
from test_thread_replacement_db import RestartedServer
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import empty_db as empty_db
from test_workbench_runner_db import _close, _started, _task
from turn_model_fixture import platform_turn

from app.application.workbench.session_service import SessionService
from app.domain.workbench.engine_release import CODEX_VERSION, ENGINE_REVISION
from app.infrastructure.workbench.repository import WorkbenchRepository


def previous_schema(conn):
    steps = later_migrations("20261222_0167_pairing_issue.py")
    with Operations.context(MigrationContext.configure(conn)):
        for step in reversed(steps):
            step.downgrade()
        assert conn.scalar(text("SELECT to_regclass('workbench_tool_grants')"))
        assert not conn.scalar(text("SELECT to_regclass('workbench_upstream_leases')"))
        instance = uuid4()
        conn.execute(
            text("""
            INSERT INTO workbench_runner_observations
                (instance, observed_at, valid_until, successful, connections)
            VALUES (:id, now(), now() + interval '60 seconds', true, 2)
        """),
            dict(id=instance),
        )
        for step in steps:
            step.upgrade()
        assert not conn.scalar(text("SELECT to_regclass('workbench_tool_grants')"))
        assert conn.scalar(text("SELECT to_regclass('workbench_upstream_leases')"))
        assert conn.scalar(text("SELECT to_regclass('mcp_rules_current')"))
        row = conn.execute(
            text("""
            SELECT connections, engine_revision, engine_versions, handshake_at
            FROM workbench_runner_observations WHERE instance=:id
        """),
            dict(id=instance),
        ).one()
        assert tuple(row) == (2, None, None, None)


async def test_upgrade_does_not_claim_handshake_from_an_old_poll(empty_db):
    async with empty_db.begin() as session:
        await (await session.connection()).run_sync(previous_schema)


def undo_engine_evidence(conn):
    with Operations.context(MigrationContext.configure(conn)):
        migration("20261230_0175_turn_engine.py").downgrade()


@pytest.mark.parametrize("kind", ["turn", "attempt"])
async def test_refuse_to_strip_live_or_historical_dispatch_evidence(db, kind):
    host = RestartedServer()
    await host.start()
    runner, _, sid, thread = await _started(
        db, host, kind="expert" if kind == "attempt" else "work"
    )
    try:
        if kind == "turn":
            async with db() as session:
                await platform_turn(
                    SessionService(WorkbenchRepository(session)),
                    sid,
                    OWNER,
                    "question",
                    "preserve",
                )
            assert await runner.run_once() == 1
            query = text(
                "SELECT engine_use FROM workbench_turn_claims WHERE request_id='preserve'"
            )
        else:
            _, ident = await _task(db, sid, "engine-retention", attempt=True)
            async with db.begin() as session:
                await WorkbenchRepository(session).update_attempt(
                    ident,
                    refs={
                        "engine_use": dict(
                            thread=thread,
                            release=ENGINE_REVISION,
                            codex=CODEX_VERSION,
                            link=None,
                            handshake_at="2026-01-01T00:00:00Z",
                        )
                    },
                )
            query = text(
                "SELECT refs->'engine_use' FROM workbench_attempts WHERE id=:id"
            ).bindparams(id=UUID(str(ident)))
    finally:
        await _close(runner)
        await host.close()

    async with db.begin() as session:
        before = await session.scalar(query)
        assert before["thread"] == thread and before["release"] == ENGINE_REVISION
        with pytest.raises(
            DBAPIError, match="Refusing to discard dispatch engine evidence"
        ):
            async with session.begin_nested():
                await (await session.connection()).run_sync(undo_engine_evidence)
        assert await session.scalar(query) == before
