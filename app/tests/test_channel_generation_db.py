"""The socket can outlive the lease that opened it, including on the same runner."""

import asyncio
import json

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from test_workbench_runner_db import (
    FakeAppServer,
    RedisPublisher,
    _answer,
    _close,
    _pending,
    _pump,
    _started,
    _task_runtime_task,
    build_runner,
    seed,
)
from turn_model_fixture import platform_turn

from app.application.workbench.session_service import SessionService
from app.infrastructure.workbench.repository import WorkbenchRepository


class OldChannel(FakeAppServer):
    async def handle(self, ws, msg):
        self.ws = ws
        return await super().handle(ws, msg)


@pytest.mark.parametrize("next_owner", ["expired", "different", "same", "renewed"])
async def test_old_channel_cannot_open_new_work_or_request_an_approval(db, next_owner):
    host = OldChannel()
    await host.start()
    runner, sb, sid, thread = await _started(db, host)
    link = runner.links[sb]
    try:
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            await platform_turn(SessionService(repo), sid, OWNER, "next", "next")
            async with repo.transaction():
                before = await conn.scalar(
                    text("select generation from workbench_sandbox_leases")
                )
                if next_owner == "renewed":
                    assert await repo.renew_leases(
                        runner_id=runner.runner_id, ttl_seconds=60
                    ) == [sb]
                else:
                    await repo.release_leases(runner_id=runner.runner_id)
                    if next_owner != "expired":
                        assert await repo.acquire_leases(
                            runner_id=runner.runner_id
                            if next_owner == "same"
                            else "other-worker",
                            ttl_seconds=60,
                        ) == [sb]
                        assert before != await conn.scalar(
                            text("select generation from workbench_sandbox_leases")
                        )
        await host.ws.send(
            json.dumps(
                {
                    "method": "turn/started",
                    "params": {"threadId": thread, "turn": {"id": "next"}},
                }
            )
        )
        await host.ws.send(
            json.dumps(
                {
                    "method": "item/started",
                    "params": {
                        "threadId": thread,
                        "turnId": "next",
                        "item": {"id": "call", "type": "mcpToolCall", "arguments": {}},
                    },
                }
            )
        )
        await host.ws.send(
            json.dumps(
                {
                    "id": "old-request",
                    "method": "item/commandExecution/requestApproval",
                    "params": {
                        "threadId": thread,
                        "turnId": "next",
                        "itemId": "item",
                        "command": "touch /home/u/x",
                        "cwd": "/home/u/research/proj",
                        "reason": "fixture",
                        "environmentId": "user-pc",
                    },
                }
            )
        )
        async with asyncio.timeout(4):
            while True:
                async with db() as conn:
                    repo = WorkbenchRepository(conn)
                    opened = await repo.list_interactions(
                        session_id=sid, status="pending"
                    )
                if opened or host.approval_decisions:
                    break
                await asyncio.sleep(0.02)
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            work = await repo.list_record_events(
                session_id=sid, types=("turn/started", "item/started")
            )
            assert not await conn.scalar(text("select count(*) from workbench_calls"))
            assert not await conn.scalar(
                text(
                    "select count(*) from workbench_commands where dispatched_at is not null and kind='turn.start'"
                )
            )
        if next_owner == "renewed":
            assert len(opened) == 1 and len(work) == 2
            assert link.active_turns[thread] == "next"
        else:
            assert not opened and not work
            assert thread not in link.active_turns
            [denied] = host.approval_decisions
            assert denied["id"] == "old-request" and "error" in denied
    finally:
        await _close(runner)
        await host.close()


async def test_retired_channel_preserves_original_receipt_without_opening_or_responding(
    db,
):
    host = OldChannel()
    await host.start()
    runner, sb, sid, thread = await _started(db, host)
    link = runner.links[sb]
    client = link.client
    try:

        async def push(method, params):
            await host.ws.send(
                json.dumps({"method": method, "params": {"threadId": thread, **params}})
            )

        await push("turn/started", {"turn": {"id": "original"}})
        for _ in range(300):
            if link.active_turns.get(thread) == "original":
                break
            await asyncio.sleep(0.01)
        assert link.active_turns.get(thread) == "original"
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            async with repo.transaction():
                await repo.release_leases(runner_id=runner.runner_id)
        await push(
            "thread/tokenUsage/updated",
            {"turnId": "unknown", "tokenUsage": host.meter.report(thread, 300)},
        )
        await push(
            "turn/completed", {"turn": {"id": "original", "status": "completed"}}
        )
        await push(
            "thread/tokenUsage/updated",
            {"turnId": "original", "tokenUsage": host.meter.report(thread, 600)},
        )
        async with asyncio.timeout(3):
            while True:
                async with db() as conn:
                    repo = WorkbenchRepository(conn)
                    rows = await repo.list_record_events(
                        session_id=sid,
                        types=("turn/completed", "thread/tokenUsage/updated"),
                    )
                if any(e["payload"].get("turnId") == "original" for e in rows):
                    break
                await asyncio.sleep(0.01)
        assert [e["type"] for e in rows] == [
            "turn/completed",
            "thread/tokenUsage/updated",
        ]
        before = len(host.requests)
        with pytest.raises(ConnectionError):
            await client.request(
                "turn/interrupt", {"threadId": thread, "turnId": "original"}
            )
        with pytest.raises(ConnectionError):
            await client.respond(800, {"decision": "accept"})
        assert len(host.requests) == before and not host.approval_decisions
        await client.close()
        with pytest.raises(ConnectionError):
            await link.ensure_connected()
    finally:
        await _close(runner)
        await host.close()


class DelayedStart(FakeAppServer):
    def __init__(self):
        super().__init__()
        self.sent = asyncio.Event()
        self.reply = asyncio.Event()

    async def handle(self, ws, msg):
        if msg["method"] == "thread/start":
            self.sent.set()
            await self.reply.wait()
        await super().handle(ws, msg)


async def test_delayed_thread_start_cannot_bind_after_the_lease_is_lost(db):
    host = DelayedStart()
    await host.start()
    _, sb, sid = await seed(db, host)
    runner = build_runner(
        db, publisher=RedisPublisher(None, "t"), runner_id="old", poll_seconds=0.05
    )
    pending = asyncio.create_task(runner.run_once())
    try:
        async with asyncio.timeout(5):
            await host.sent.wait()
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            async with repo.transaction():
                await repo.release_leases(runner_id=runner.runner_id)
        host.reply.set()
        assert await pending == 1
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            assert not (await repo.get_session(sid))["thread_id"]
            assert not await repo.list_record_events(
                session_id=sid, types=("session/thread_started",)
            )
            assert (
                await conn.scalar(text("select dispatch_state from workbench_commands"))
                == "sent"
            )
        assert not runner.links[sb].live_threads
        assert await runner.run_once() == 0
        async with db() as conn:
            assert (
                await conn.scalar(text("select dispatch_state from workbench_commands"))
                == "check"
            )
        assert [r["method"] for r in host.requests] == ["initialize", "thread/start"]
    finally:
        host.reply.set()
        await asyncio.gather(pending, return_exceptions=True)
        await _close(runner)
        await host.close()


async def test_claim_from_before_reacquisition_cannot_open_a_fresh_socket(db):
    host = FakeAppServer()
    await host.start()
    _, sb, sid = await seed(db, host)
    runner = build_runner(
        db, publisher=RedisPublisher(None, "t"), runner_id="prior", poll_seconds=0.05
    )
    rid = runner.runner_id
    try:
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            async with repo.transaction():
                assert await repo.acquire_leases(runner_id=rid, ttl_seconds=60) == [sb]
                [cmd] = await repo.claim_commands(claimed_by=rid)
                await repo.require_dispatch(cmd, begin=True)
            async with repo.transaction():
                await repo.release_leases(runner_id=rid)
                await repo.enqueue_command(
                    session_id=sid,
                    sandbox_id=sb,
                    kind="session.start_thread",
                    payload={},
                )
                assert await repo.acquire_leases(runner_id=rid, ttl_seconds=60) == [sb]
                assert str(cmd["lease_generation"]) != await repo.sandbox_generation(
                    sb, runner_id=rid
                )
        with pytest.raises(ConnectionError, match="lease"):
            await runner.handle(cmd)
        assert not host.requests
    finally:
        await _close(runner)
        await host.close()


async def test_task_grant_does_not_survive_handoff_during_a_reply(db, monkeypatch):
    host = FakeAppServer()
    await host.start()
    runner, sb, sid, _ = await _started(db, host, kind="expert")
    link = runner.links[sb]
    wait = link._wait_answer

    async def relinquish(*args, **kwargs):
        answer = await wait(*args, **kwargs)
        assert answer[0]["decision"] == "accept" and answer[0]["task_permission_digest"]
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            async with repo.transaction():
                await repo.release_leases(runner_id=runner.runner_id)
        return answer

    monkeypatch.setattr(link, "_wait_answer", relinquish)
    try:
        await _task_runtime_task(db, sid, "NEED_APPROVAL_TWICE SCOPED", "handoff-01")
        await _pump(runner)
        [opened] = await _pending(db, sid, "tool_approval")
        await _answer(
            db,
            sb,
            sid,
            opened,
            {
                "decision": "accept",
                "task_permission_digest": opened["prompt"]["subject"][
                    "task_permission"
                ]["digest"],
            },
        )
        await runner.run_once()
        for _ in range(300):
            if host.approval_decisions:
                break
            await asyncio.sleep(0.01)
        assert host.approval_decisions and "error" in host.approval_decisions[0]
        async with db() as conn:
            assert (
                await conn.scalar(
                    text("select status from workbench_interactions where id=:id"),
                    {"id": opened["id"]},
                )
                == "consumed"
            )
            assert not await conn.scalar(
                text("select count(*) from workbench_native_grants")
            )
            assert not await conn.scalar(
                text(
                    "select count(*) from workbench_approval_log where decision='accept'"
                )
            )
    finally:
        await runner._shutdown()
        await host.close()
