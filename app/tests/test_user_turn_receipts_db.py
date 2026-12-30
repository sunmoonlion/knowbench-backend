"""User turn acceptance and queueing are atomic, retries share the original receipt."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import OWNER, seed
from test_workbench_ledger_db import db as db
from turn_model_fixture import default_choice, platform_turn

from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints import workbench_routes as routes


@pytest.mark.parametrize("retry", [False, True])
async def test_acceptance_and_queue(db, monkeypatch, retry):
    _, _, sid = await seed(db)
    async with db() as s:
        proof = await default_choice(
            routes.SessionService(WorkbenchRepository(s)), OWNER, sid
        )
    body = routes.StartTurn(
        resources=routes.MessageResources(mode="session"),
        text="比较两份测试记录",
        request_id="same-first-turn",
        model_choice=proof,
    )
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as missing:
        routes.StartTurn.model_validate(body.model_dump(exclude={"resources"}))
    assert [item["loc"] for item in missing.value.errors()] == [("resources",)]
    monkeypatch.setattr(routes, "ensure_data_session", AsyncMock())
    monkeypatch.setattr(routes, "knowbase_v2", lambda: None)
    monkeypatch.setattr(routes, "publish_commands_wakeup", AsyncMock())
    if not retry:
        monkeypatch.setattr(
            WorkbenchRepository,
            "enqueue_command",
            AsyncMock(side_effect=RuntimeError("queue unavailable")),
        )

    async def submit():
        async with db() as session:
            return await routes.start_turn(
                sid, body, SimpleNamespace(actor_id=OWNER), session, AsyncMock()
            )

    if retry:
        first, second = await asyncio.gather(submit(), submit())
        assert first == second
        from app.application.errors.exceptions import AppException

        changed_budget = proof.platform_budget.model_copy(update={"limit": "1"})
        body = body.model_copy(
            update={
                "model_choice": proof.model_copy(
                    update={"platform_budget": changed_budget}
                )
            }
        )
        with pytest.raises(AppException) as stale:
            await submit()
        assert stale.value.status_code == 409

        body = routes.StartTurn(
            resources=routes.MessageResources(mode="session"),
            text="different request",
            request_id=body.request_id,
            model_choice=proof,
        )
        with pytest.raises(AppException) as changed:
            await submit()
        assert changed.value.status_code == 409
    else:
        with pytest.raises(RuntimeError, match="queue unavailable"):
            await submit()
    async with db() as session:
        events = await WorkbenchRepository(session).list_record_events(
            session_id=sid, types=("turn/requested",)
        )
        commands = await session.scalar(
            text(
                "select count(*) from workbench_commands where session_id=:s and kind='turn.start'"
            ),
            {"s": sid},
        )
        assert (len(events), commands) == ((1, 1) if retry else (0, 0))
        if retry:
            assert (
                events[0]["payload"]["agent_dispatch"]["platform_budget"]
                == proof.platform_budget.model_dump()
            )


@pytest.mark.parametrize(
    "point", ["create_session", "enqueue_command", "record_turn_request"]
)
async def test_failed_acceptance_does_not_strand_a_session_or_dispatch(
    db, monkeypatch, point
):
    from uuid import uuid4

    from app.application.workbench.session_service import SessionService

    await seed(db)
    request = str(uuid4())
    async with db() as session:
        repo = WorkbenchRepository(session)
        service = SessionService(repo)
        old = getattr(repo, point)

        async def interrupted(*args, **kwargs):
            await old(*args, **kwargs)
            raise RuntimeError("response interrupted")

        with monkeypatch.context() as scoped:
            scoped.setattr(repo, point, interrupted)
            with pytest.raises(RuntimeError, match="response interrupted"):
                await platform_turn(
                    service, None, OWNER, "test", request, first_kind="chat"
                )
        counts = (
            await session.execute(
                text("""
            SELECT (SELECT count(*) FROM workbench_sessions),(SELECT count(*) FROM workbench_commands),
                   (SELECT count(*) FROM workbench_turn_requests),(SELECT count(*) FROM workbench_session_events WHERE event_type='turn/requested')
        """)
            )
        ).one()
        assert tuple(counts) == (1, 0, 0, 0)
        _, receipt = await platform_turn(
            service, None, OWNER, "test", request, first_kind="chat"
        )
        assert await service.lookup_turn(OWNER, request) == receipt


async def test_only_the_accepted_request_can_bind_a_retry(db):
    from uuid import uuid4

    from app.application.workbench.session_service import SessionService
    from app.domain.workbench.errors import IdempotencyConflict

    _, _, sid = await seed(db)
    request = str(uuid4())
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = SessionService(repo)
        _, original = await platform_turn(svc, sid, OWNER, "same", request)
        _, replay = await platform_turn(svc, sid, OWNER, "same", request)
        assert replay == {**original, "_replay": True}
        with pytest.raises(IdempotencyConflict):
            await platform_turn(svc, None, OWNER, "same", request, first_kind="chat")
        with pytest.raises(IdempotencyConflict):
            await platform_turn(svc, sid, OWNER, "different", request)
        assert (
            await session.scalar(text("select count(*) from workbench_commands")) == 1
        )
        [event] = await repo.list_record_events(
            session_id=sid, types=("turn/requested",)
        )
        assert event["cursor"] == original["cursor"]
        assert event["payload"]["command_id"] == original["command_id"]
        assert event["payload"]["agent_dispatch"]


@pytest.mark.parametrize(
    "change", ["unbound", "wrong_sender", "different_text", "no_cap", "wrong_scene"]
)
async def test_an_unbound_turn_never_gets_dispatched(db, change):
    from app.application.workbench.session_service import SessionService

    _, _, sid = await seed(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        _, receipt = await platform_turn(
            SessionService(repo), sid, OWNER, "hello", "req"
        )
        async with repo.transaction():
            if change == "unbound":
                await session.execute(
                    text("delete from workbench_turn_requests where command_id=:id"),
                    {"id": receipt["command_id"]},
                )
            elif change in ("no_cap", "wrong_scene"):
                # The event and command agree, but neither authorizes this scene.
                stmt = (
                    "payload #- '{agent_dispatch,platform_budget}'"
                    if change == "no_cap"
                    else """jsonb_set(payload,'{agent_dispatch,platform_budget,scene}','"expert"')"""
                )
                await session.execute(
                    text(f"update workbench_commands set payload={stmt} where id=:id"),
                    {"id": receipt["command_id"]},
                )
                await session.execute(
                    text(f"""update workbench_session_events set payload={stmt}
                    where session_id=:sid and cursor=:cursor"""),
                    dict(sid=sid, cursor=receipt["cursor"]),
                )
            else:
                field, value = (
                    ("by", "worker")
                    if change == "wrong_sender"
                    else ("text", "another")
                )
                await session.execute(
                    text("""update workbench_session_events set payload=payload ||
                    jsonb_build_object(cast(:field as text),cast(:value as text))
                    where session_id=:sid and cursor=:cursor"""),
                    dict(field=field, value=value, sid=sid, cursor=receipt["cursor"]),
                )
            await repo.acquire_leases(runner_id="worker", ttl_seconds=60)
            assert not await repo.claim_commands(claimed_by="worker")
            assert not await session.scalar(
                text("select count(*) from workbench_turn_claims")
            )
            assert not await session.scalar(
                text(
                    "select count(*) from workbench_commands where dispatched_at is not null"
                )
            )


async def test_receipt_migration_preserves_the_original_request_and_claim(db):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory
    from test_workbench_ledger_db import ROOT

    from app.application.workbench.session_service import SessionService

    migration = (
        ScriptDirectory(str(ROOT / "alembic")).get_revision("20261216_0096").module
    )

    def migrate(connection, direction):
        with Operations.context(MigrationContext.configure(connection)):
            getattr(migration, direction)()

    _, _, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = SessionService(repo)
        _, original = await platform_turn(svc, sid, OWNER, "hello", "before")
        async with repo.transaction():
            await repo.acquire_leases(runner_id="worker", ttl_seconds=60)
            [cmd] = await repo.claim_commands(claimed_by="worker")
            assert str(cmd["id"]) == original["command_id"]
            conn = await s.connection()
            for direction, expected in (("downgrade", 4), ("upgrade", 0)):
                await conn.run_sync(migrate, direction)
                assert (
                    await s.scalar(
                        text("""select count(*) from pg_indexes where schemaname=current_schema()
                    and indexname in ('ix_workbench_turn_command','ix_user_turn_command_history',
                    'ix_workbench_turn_request','ix_turn_request_history')""")
                    )
                    == expected
                )
                assert await s.scalar(
                    text("""select count(*) from information_schema.columns where table_schema=current_schema()
                    and table_name='workbench_turn_requests' and column_name='tracks_claims'""")
                ) == int(expected > 0)
            await repo.require_dispatch(cmd, begin=True)
            assert (
                await s.scalar(
                    text(
                        "select count(*) from workbench_turn_claims where dispatch_started_at is not null"
                    )
                )
                == 1
            )
        _, replay = await platform_turn(svc, sid, OWNER, "hello", "before")
        assert replay == {**original, "_replay": True}
        assert await s.scalar(text("select count(*) from workbench_commands")) == 1
