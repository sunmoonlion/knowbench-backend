"""PostgreSQL migration invariants for the program and Skill evidence tables."""

from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError, IntegrityError
from test_calls_db import later_migrations, migration
from test_workbench_ledger_db import ROOT
from test_workbench_ledger_db import empty_db as empty_db


def _catalog(conn: Connection) -> set[tuple]:
    # Compare semantics, not transient OIDs or physical column positions.
    return {
        tuple(row)
        for row in conn.execute(
            text("""
        SELECT 'column', c.relname, a.attname, format_type(a.atttypid, a.atttypmod),
               a.attnotnull::text, pg_get_expr(d.adbin,d.adrelid)
        FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
        LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
        WHERE c.relnamespace=current_schema()::regnamespace AND c.relkind='r'
          AND a.attnum>0 AND NOT a.attisdropped
        UNION ALL
        SELECT 'constraint', conrelid::regclass::text, conname,
               pg_get_constraintdef(oid), convalidated::text, NULL
        FROM pg_constraint WHERE connamespace=current_schema()::regnamespace
        UNION ALL
        SELECT 'index', tablename, indexname, indexdef, NULL, NULL
        FROM pg_indexes WHERE schemaname=current_schema()
    """)
        )
    }


def _round_trip(conn: Connection) -> None:
    chain = []
    previous = "20261220_0151"
    for number in range(152, 167):
        revision = f"20261221_{number:04}"
        (path,) = (ROOT / "alembic/versions").glob(f"{revision}_*.py")
        step = migration(path.name)
        assert (step.revision, step.down_revision) == (revision, previous)
        chain.append(step)
        previous = revision
    # Later steps also replace constraints on attempts, tasks and sessions.
    # Always unwind them first and compare the entire restored catalog.
    for step in later_migrations("20261221_0166_program_entries.py"):
        assert step.down_revision == previous
        chain.append(step)
        previous = step.revision
    original = _catalog(conn)
    with Operations.context(MigrationContext.configure(conn)):
        for step in reversed(chain):
            step.downgrade()
        assert (
            conn.scalar(text("SELECT to_regclass('workbench_program_defaults')"))
            is None
        )
        for step in chain:
            step.upgrade()
    assert _catalog(conn) == original


async def test_program_migrations_preserve_columns_constraints_and_indexes(empty_db):
    async with empty_db.begin() as session:
        await (await session.connection()).run_sync(_round_trip)


def _check_defaults_guard(conn: Connection) -> None:
    owner, operation = uuid4(), uuid4()
    conn.execute(
        text("""
        INSERT INTO workbench_program_defaults (owner_actor_id, revision, operation_id, choices)
        VALUES (:owner, 1, :op, '{"chat":[], "work":[]}'::jsonb)
    """),
        {"owner": owner, "op": operation},
    )
    step = migration("20261221_0163_program_defaults.py")
    with (
        Operations.context(MigrationContext.configure(conn)),
        pytest.raises(DBAPIError, match="Keep program defaults and their receipts"),
        conn.begin_nested(),
    ):
        step.downgrade()
    assert conn.execute(
        text("""
        SELECT operation_id,revision,choices FROM workbench_program_defaults
        WHERE owner_actor_id=:owner
    """),
        {"owner": owner},
    ).one() == (operation, 1, {"chat": [], "work": []})


async def test_defaults_downgrade_keeps_the_original_operation_even_with_empty_choices(
    empty_db,
):
    async with empty_db.begin() as session:
        await (await session.connection()).run_sync(_check_defaults_guard)


def _publisher_step(conn: Connection, name: str) -> None:
    module = migration("20261221_0165_platform_programs.py")
    with Operations.context(MigrationContext.configure(conn)):
        getattr(module, name)()


async def test_publisher_migration_keeps_existing_private_keys_and_platform_releases(
    empty_db,
):

    data = dict(
        owner=uuid4(),
        source=uuid4(),
        operation=uuid4(),
        digest="sha256:" + "f" * 64,
        fingerprint="f" * 64,
    )
    version = text("""
        INSERT INTO workbench_registry_sources
            (owner_actor_id,source_id,version,kind,name,content,digest,program_contract,registered_at)
        VALUES (:owner,:source,1,'script','example.py','print(1)',:digest,
                '{"purpose":"sample","input_schema":{},"output_schema":{},"entrypoint":{},"environment":{}}',now())
    """)
    change = text("""
        INSERT INTO workbench_program_changes
            (owner_actor_id, operation_id, source_id, version, digest,command_digest,
             revision, action, impact,impact_digest,changed_at)
        VALUES (:owner,:operation,:source,1,:digest,:fingerprint,1,'disable','{}',:fingerprint,now())
    """)
    async with empty_db.begin() as session:
        await (await session.connection()).run_sync(_publisher_step, "downgrade")
        await session.execute(version, data)
        await session.execute(change, data)
    async with empty_db.begin() as session:
        await (await session.connection()).run_sync(_publisher_step, "upgrade")
        # Both publishers may use the same source and version. The existing
        # private operation cannot be attributed to a different customer.
        await session.execute(
            text("""
            INSERT INTO workbench_registry_sources
                (owner_actor_id,source_id,version,kind,name,content,digest,program_contract,registered_at,platform_release)
            SELECT NULL,source_id,version,kind,name,content,digest,program_contract,registered_at,:digest
            FROM workbench_registry_sources WHERE owner_actor_id=:owner AND source_id=:source
        """),
            data,
        )
    with pytest.raises(IntegrityError, match="foreign key"):
        async with empty_db.begin() as session:
            await session.execute(
                change, {**data, "owner": uuid4(), "operation": uuid4()}
            )
    with pytest.raises(DBAPIError, match="Keep platform program releases"):
        async with empty_db.begin() as session:
            await (await session.connection()).run_sync(_publisher_step, "downgrade")
    async with empty_db.begin() as session:
        assert (
            await session.scalar(
                text(
                    "SELECT count(*) FROM workbench_registry_sources WHERE source_id=:source"
                ),
                data,
            )
            == 2
        )
        assert (
            await session.scalar(
                text(
                    "SELECT owner_actor_id FROM workbench_program_changes WHERE operation_id=:operation"
                ),
                data,
            )
            == data["owner"]
        )
        assert (
            await session.scalar(text("SELECT to_regclass('ix_registry_publisher')"))
            is not None
        )
