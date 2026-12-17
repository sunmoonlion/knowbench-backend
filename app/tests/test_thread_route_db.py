"""The receiver must resolve one thread, owner, environment and sandbox."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_workbench_agent_reports_db import prepare, records
from test_workbench_ledger_db import OWNER, seed
from test_workbench_ledger_db import db as db
from turn_model_fixture import platform_turn

from app.application.workbench.agent_reports import record_agent_reports
from app.application.workbench.session_service import SessionService
from app.domain.workbench.errors import StaleStateVersion
from app.infrastructure.workbench.repository import WorkbenchRepository


@pytest.mark.parametrize("fault", ["duplicate", "target", "sandbox"])
async def test_link_report_needs_a_unique_supported_recipient(db, fault):
    env, first, item = await prepare(db)
    _, peer, second = await seed(db, owner=str(uuid4()))
    thread = item["report"]["threadId"]
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            if fault == "duplicate":
                await s.execute(
                    text("UPDATE workbench_sessions SET thread_id=:t WHERE id=:id"),
                    {"t": thread, "id": second},
                )
            elif fault == "target":
                await s.execute(
                    text(
                        "UPDATE workbench_sessions SET agent_target='reserved' WHERE id=:id"
                    ),
                    {"id": first},
                )
            else:
                await s.execute(
                    text("UPDATE workbench_sessions SET sandbox_id=:sb WHERE id=:id"),
                    {"id": first, "sb": peer},
                )
            assert await record_agent_reports(
                repo, owner=OWNER, environment_id=env, reports=[item]
            ) == [{"receipt": item["receipt"], "status": "rejected"}]
    for sid in (first, second):
        assert not await records(db, sid)


async def test_two_sandboxes_cannot_bind_the_same_native_thread(db):
    _, _, first = await seed(db)
    _, _, second = await seed(db, owner=str(uuid4()))
    thread = str(uuid4())

    async def claim(sid):
        async with db() as s:
            repo = WorkbenchRepository(s)
            try:
                async with repo.transaction():
                    await repo.set_session_thread(sid, thread)
            except StaleStateVersion:
                return None
            return sid

    winners = [sid for sid in await asyncio.gather(claim(first), claim(second)) if sid]
    assert len(winners) == 1
    async with db() as s:
        repo = WorkbenchRepository(s)
        assert str((await repo.get_session_by_thread(thread))["id"]) == winners[0]
        loser = second if winners[0] == first else first
        assert not (await repo.get_session(loser))["thread_id"]


@pytest.mark.parametrize("fault", ["duplicate", "sandbox", "environment"])
async def test_pending_turn_cannot_lease_an_ambiguous_or_foreign_context(db, fault):
    env, sandbox, first = await seed(db)
    _, _, second = await seed(db, owner=str(uuid4()))
    thread = str(uuid4())
    async with db() as s:
        repo = WorkbenchRepository(s)
        service = SessionService(repo)
        async with repo.transaction():
            await repo.set_session_thread(first, thread)
        await platform_turn(service, first, OWNER, "same", "original")
        async with repo.transaction():
            if fault == "duplicate":
                await s.execute(
                    text("UPDATE workbench_sessions SET thread_id=:t WHERE id=:id"),
                    {"t": thread, "id": second},
                )
            elif fault == "sandbox":
                await s.execute(
                    text(
                        "UPDATE workbench_sandboxes SET owner_actor_id=:owner WHERE id=:sb"
                    ),
                    {"owner": str(uuid4()), "sb": sandbox},
                )
            else:
                await s.execute(
                    text(
                        "UPDATE workbench_environments SET owner_actor_id=:owner WHERE id=:env"
                    ),
                    {"owner": str(uuid4()), "env": env},
                )
            assert not await repo.acquire_leases(runner_id="worker", ttl_seconds=30)
            assert not await repo.claim_commands(claimed_by="worker")
        assert (await service.lookup_turn(OWNER, "original"))[
            "status"
        ] == "verification_required"


@pytest.mark.parametrize("fault", ["duplicate", "replaced", "target"])
async def test_late_notification_cannot_follow_an_old_cached_session(db, fault):
    from test_workbench_runner_db import FakeAppServer, _close, _started

    fake = FakeAppServer()
    await fake.start()
    runner, sb, first, thread = await _started(db, fake)
    try:
        link = runner.links[sb]
        assert link.threads[thread] == first
        _, _, second = await seed(db, owner=str(uuid4()))
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                if fault == "duplicate":
                    await s.execute(
                        text("UPDATE workbench_sessions SET thread_id=:t WHERE id=:id"),
                        {"t": thread, "id": second},
                    )
                elif fault == "replaced":
                    await repo.set_session_thread(first, str(uuid4()))
                else:
                    await s.execute(
                        text(
                            "UPDATE workbench_sessions SET agent_target='reserved' WHERE id=:id"
                        ),
                        {"id": first},
                    )
        await link.on_notification(
            "turn/started", {"threadId": thread, "turn": {"id": "late"}}
        )
        assert thread not in link.active_turns
        async with db() as s:
            repo = WorkbenchRepository(s)
            for sid in (first, second):
                assert not await repo.list_record_events(
                    session_id=sid, types=("turn/started",)
                )
            assert not await link.session_for_thread(thread, repo)
    finally:
        await _close(runner)
        await fake.close()


async def test_ownership_changed_after_claim_prevents_dispatch(db):
    _, sb, first = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        service = SessionService(repo)
        await platform_turn(service, first, OWNER, "queued", "queued")
        async with repo.transaction():
            assert await repo.acquire_leases(runner_id="worker", ttl_seconds=30) == [sb]
            [cmd] = await repo.claim_commands(claimed_by="worker")
            await s.execute(
                text(
                    "UPDATE workbench_sandboxes SET owner_actor_id=:owner WHERE id=:sb"
                ),
                {"owner": str(uuid4()), "sb": sb},
            )
        with pytest.raises(StaleStateVersion):
            async with repo.transaction():
                await repo.require_dispatch(cmd, begin=True)
        assert (await service.lookup_turn(OWNER, "queued"))[
            "status"
        ] == "verification_required"
        assert not await s.scalar(
            text(
                "SELECT count(*) FROM workbench_commands WHERE dispatched_at IS NOT NULL"
            )
        )


async def test_locked_recipient_allows_event_foreign_key_without_cursor_deadlock(db):
    _, _, sid = await seed(db)
    thread = str(uuid4())
    async with db() as s, db() as writer:
        repo = WorkbenchRepository(s)
        events = WorkbenchRepository(writer)
        async with repo.transaction():
            await repo.set_session_thread(sid, thread)
        async with repo.transaction():
            locked = await repo.get_session_by_thread(thread, for_update=True)
            assert locked and str(locked["id"]) == sid
            async with events.transaction():
                # A concurrent attempt may already own the event cursor. Its
                # foreign key must not wait on the recipient's state lock.
                await writer.execute(text("SET LOCAL lock_timeout='1s'"))
                other = await events.append_event(
                    session_id=sid,
                    kind="record",
                    event_type="attempt/opened",
                    payload={},
                )
            notification = await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/started",
                payload={"threadId": thread, "turn": {"id": "first"}},
            )
            assert notification["cursor"] == other["cursor"] + 1
