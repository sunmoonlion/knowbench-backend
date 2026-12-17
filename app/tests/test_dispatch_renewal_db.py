"""A healthy command can need longer than a poll's lease to receive its native reply."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from test_workbench_runner_db import TOKEN, FakeAppServer, RedisPublisher, build_runner
from turn_model_fixture import platform_turn

from app.application.workbench.session_service import SessionService
from app.domain.workbench.errors import StaleStateVersion
from app.infrastructure.workbench.repository import WorkbenchRepository


class WaitingServer(FakeAppServer):
    def __init__(self):
        super().__init__()
        self.received = asyncio.Event()
        self.answer = asyncio.Event()

    async def handle(self, ws, msg):
        if msg["method"] == "turn/start":
            self.received.set()
            await self.answer.wait()
        await super().handle(ws, msg)


async def question(db, host):
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            sb = await repo.register_sandbox(
                owner_actor_id=OWNER,
                app_server_url=f"ws://127.0.0.1:{host.port}",
                token_ref=f"inline:{TOKEN}",
                codex_version="0.170.0",
            )
        await platform_turn(
            SessionService(repo), None, OWNER, "first", str(uuid4()), first_kind="chat"
        )
        return sb


@pytest.mark.parametrize("transient_error", [False, True])
async def test_slow_first_reply_keeps_the_original_lease_and_receipt(
    db, monkeypatch, transient_error
):
    host = WaitingServer()
    await host.start()
    runner = build_runner(db, publisher=RedisPublisher(None, "t"), runner_id="waiting")
    runner.lease_ttl_seconds = 3
    sb = await question(db, host)
    attempts = []
    original = WorkbenchRepository.renew_leases

    async def renew(repo, **kwargs):
        if kwargs.get("generations"):
            attempts.append(kwargs["generations"])
            if transient_error and len(attempts) == 1:
                raise TimeoutError("one simulated renewal failure")
        return await original(repo, **kwargs)

    monkeypatch.setattr(WorkbenchRepository, "renew_leases", renew)
    poll = asyncio.create_task(runner.run_once())
    try:
        async with asyncio.timeout(7):
            await host.received.wait()
        generation = runner.links[sb].generation
        await asyncio.sleep(runner.lease_ttl_seconds + 0.25)
        async with db() as s:
            current = await WorkbenchRepository(s).sandbox_generation(
                sb, runner_id=runner.runner_id
            )
        host.answer.set()
        assert await poll == 1
        assert [m["method"] for m in host.requests].count("turn/start") == 1
        async with db() as s:
            state = await s.scalar(
                text("select dispatch_state from workbench_commands")
            )
            receipts = await s.scalar(
                text(
                    "select count(*) from workbench_session_events where event_type='turn/accepted'"
                )
            )
        assert (current == generation, state, receipts) == (True, "confirmed", 1)
        assert len(attempts) >= 2 and all(item == [generation] for item in attempts)
        assert not any(
            t.get_name() == "workbench-dispatch-renewal" for t in asyncio.all_tasks()
        )
    finally:
        host.answer.set()
        await asyncio.gather(poll, return_exceptions=True)
        await runner._shutdown()
        await host.close()


@pytest.mark.parametrize("next_holder", ["expired", "other", "same"])
async def test_renewal_never_extends_a_released_or_reacquired_lease(
    db, monkeypatch, next_holder
):
    host = WaitingServer()
    await host.start()
    runner = build_runner(db, publisher=RedisPublisher(None, "t"), runner_id="waiting")
    runner.lease_ttl_seconds = 3
    sb = await question(db, host)
    renewal = asyncio.Event()
    changed = []
    original = WorkbenchRepository.renew_leases

    async def observe(repo, **kwargs):
        result = await original(repo, **kwargs)
        if kwargs.get("generations"):
            changed.extend(result)
            renewal.set()
        return result

    monkeypatch.setattr(WorkbenchRepository, "renew_leases", observe)
    poll = asyncio.create_task(runner.run_once())
    try:
        async with asyncio.timeout(7):
            await host.received.wait()
        async with db() as s:
            repo = WorkbenchRepository(s)
            await platform_turn(
                SessionService(repo),
                None,
                OWNER,
                "second",
                str(uuid4()),
                first_kind="chat",
            )
            async with repo.transaction():
                await repo.release_leases(runner_id=runner.runner_id)
                if next_holder != "expired":
                    rid = runner.runner_id if next_holder == "same" else "next"
                    assert await repo.acquire_leases(runner_id=rid, ttl_seconds=60) == [
                        sb
                    ]
                    assert (
                        await repo.sandbox_generation(sb, runner_id=rid)
                        != runner.links[sb].generation
                    )
                validity = text("select expires_at from workbench_sandbox_leases")
                expiry = await s.scalar(validity)
        async with asyncio.timeout(4):
            await renewal.wait()
        host.answer.set()
        assert await poll == 1
        assert not changed
        async with db() as s:
            assert await s.scalar(validity) == expiry
            assert not await s.scalar(
                text(
                    "select count(*) from workbench_session_events where event_type='turn/accepted'"
                )
            )
            assert sorted(
                await s.scalars(text("select dispatch_state from workbench_commands"))
            ) == ["ready", "sent"]
        assert [m["method"] for m in host.requests].count("turn/start") == 1
    finally:
        host.answer.set()
        await asyncio.gather(poll, return_exceptions=True)
        await runner._shutdown()
        await host.close()


@pytest.mark.parametrize("operation", ["renew", "receive", "begin", "finish"])
async def test_waiting_for_a_row_lock_cannot_revive_the_lease(db, operation):
    host = WaitingServer()
    await host.start()
    try:
        sb = await question(db, host)
        async with db() as first, db() as second:
            a, b = WorkbenchRepository(first), WorkbenchRepository(second)
            backend = await second.scalar(text("select pg_backend_pid()"))
            async with a.transaction():
                assert await a.acquire_leases(runner_id="waiting", ttl_seconds=1) == [
                    sb
                ]
                [cmd] = await a.claim_commands(claimed_by="waiting")
                if operation == "finish":
                    await a.require_dispatch(cmd, begin=True)
            async with a.transaction():
                if operation in ("begin", "finish"):
                    await first.execute(
                        text("select id from workbench_commands for update")
                    )
                else:
                    await first.execute(
                        text(
                            "select sandbox_id from workbench_sandbox_leases for update"
                        )
                    )

                async def check():
                    async with b.transaction():
                        if operation == "begin":
                            try:
                                await b.require_dispatch(cmd, begin=True)
                            except StaleStateVersion:
                                return False
                            return True
                        if operation == "finish":
                            return await b.finish_command(
                                cmd["id"],
                                claimed_by="waiting",
                                claimed_at=cmd["claimed_at"],
                                lease_generation=str(cmd["lease_generation"]),
                            )
                        if operation == "renew":
                            return await b.renew_leases(
                                runner_id="waiting", ttl_seconds=60
                            )
                        return await b.sandbox_generation(
                            sb, runner_id="waiting", lock=True
                        )

                pending = asyncio.create_task(check())
                for _ in range(100):
                    if await first.scalar(
                        text("select pg_backend_pid() = any(pg_blocking_pids(:pid))"),
                        {"pid": backend},
                    ):
                        break
                    await asyncio.sleep(0.005)
                else:
                    pytest.fail("verification did not wait for the locked lease")
                await asyncio.sleep(1.05)
            assert not await pending
            assert not await a.sandbox_held(sb)
            assert await first.scalar(
                text("select dispatch_state from workbench_commands")
            ) == ("sent" if operation == "finish" else "ready")
    finally:
        await host.close()
