"""Exercise an actual upgrade, never manufacture a live permission after migration."""

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from test_calls_db import migration


def change_schema(conn, direction):
    module = migration("20261230_0172_retire_tool_grants.py")
    with Operations.context(MigrationContext.configure(conn)):
        getattr(module, direction)()


async def previous_grant(session, sid, tid, category, owner):
    conn = await session.connection()
    await conn.run_sync(change_schema, "downgrade")
    decision = await session.scalar(
        text("""INSERT INTO workbench_tool_grants
        (session_id,task_id,category,granted_by) VALUES (:s,:t,:c,:o) RETURNING id"""),
        {"s": sid, "t": tid, "c": category, "o": owner},
    )
    await conn.run_sync(change_schema, "upgrade")
    assert not await session.scalar(text("SELECT to_regclass('workbench_tool_grants')"))
    assert (
        await session.scalar(text("SELECT id FROM workbench_retired_grant_evidence"))
        == decision
    )
