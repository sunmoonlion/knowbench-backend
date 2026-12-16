"""Only empty lists may be removed. Rollback restores the immutable schema."""

from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_calls_db import migration
from test_workbench_ledger_db import db as db


@pytest.mark.parametrize(
    "table", ["workbench_knowbot_pins", "workbench_hidden_experts"]
)
async def test_personal_list_roundtrip_requires_empty_tables(db, table):
    module = migration("20261216_0102_retire_market_pins.py")

    def apply(sync, operation):
        with Operations.context(MigrationContext.configure(sync)):
            operation()

    async with db() as s, s.begin():
        conn = await s.connection()
        check = text("""select to_regclass('workbench_knowbot_pins'),
            to_regclass('workbench_hidden_experts'),
            to_regprocedure('workbench_knowbot_pins_never_change()')""")
        assert tuple((await s.execute(check)).one()) == (None, None, None)
        await conn.run_sync(apply, module.downgrade)
        assert all((await s.execute(check)).one())
        async with s.begin_nested() as restored:
            owner = uuid4()
            if table == "workbench_knowbot_pins":
                await s.execute(
                    text("""insert into workbench_knowbot_pins
                   (owner_actor_id,owner_subject,knowbot_id,version,digest,manifest)
                   values (:owner,'demo',:expert,'1','digest','{}')"""),
                    {"owner": owner, "expert": uuid4()},
                )
                with pytest.raises(DBAPIError, match="never changes"):
                    async with s.begin_nested():
                        await s.execute(
                            text("update workbench_knowbot_pins set version='2'")
                        )
            else:
                await s.execute(
                    text("""insert into workbench_hidden_experts
                    (owner_actor_id,profile_id) values (:owner,'demo')"""),
                    {"owner": owner},
                )
            with pytest.raises(DBAPIError, match="personal expert list is not empty"):
                async with conn.begin_nested():
                    await conn.run_sync(apply, module.upgrade)
            assert str(
                await s.scalar(text(f"select owner_actor_id from {table}"))
            ) == str(owner)
            await restored.rollback()
        await conn.run_sync(apply, module.upgrade)
        assert tuple((await s.execute(check)).one()) == (None, None, None)
