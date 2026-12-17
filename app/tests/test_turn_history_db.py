"""Drop the native turn/start result, then allow only a bound history read."""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from test_workbench_runner_db import FakeAppServer, _started
from turn_model_fixture import default_choice, platform_turn

from app.application.workbench.session_service import SessionService
from app.bootstrap.workbench import build_runner
from app.domain.workbench.errors import StaleStateVersion
from app.infrastructure.workbench.publisher import RedisPublisher
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.runtime_issues import _claim_history


class LostStart(FakeAppServer):
    def __init__(self, mode):
        super().__init__()
        self.mode = mode
        self.reading = asyncio.Event()
        self.release = asyncio.Event()
        self.original = {}

    async def handle(self, ws, msg):
        method, params = msg["method"], msg.get("params") or {}
        if method == "turn/start":
            self.original = params
            if self.mode == "prompt_conflict":
                reply = asyncio.get_running_loop().create_future()
                self._pending[912] = reply
                await ws.send(
                    json.dumps(
                        {
                            "id": 912,
                            "method": "item/permissions/requestApproval",
                            "params": {
                                "threadId": params["threadId"],
                                "turnId": "actual",
                                "turn": {"id": "other"},
                            },
                        }
                    )
                )
                try:
                    await asyncio.wait_for(reply, timeout=3)
                finally:
                    await ws.close()
                return
            if self.mode in ("client_conflict", "turn_conflict"):
                data = {"threadId": params["threadId"], "turnId": "actual"}
                if self.mode == "client_conflict":
                    method = "item/completed"
                    data["item"] = {
                        "type": "userMessage",
                        "id": "native",
                        "clientId": "other",
                        "content": [
                            {"type": "text", "text": "same", "text_elements": []}
                        ],
                    }
                else:
                    method = "turn/completed"
                    data["turn"] = {"id": "other", "status": "completed"}
                await ws.send(json.dumps({"method": method, "params": data}))
            if self.mode in ("reasoning_partial", "reasoning_conflict"):
                await ws.send(
                    json.dumps(
                        {
                            "method": "item/started",
                            "params": {
                                "threadId": params["threadId"],
                                "turnId": "actual",
                                "item": {
                                    "id": "r"
                                    if self.mode == "reasoning_partial"
                                    else "other",
                                    "type": "reasoning",
                                    "summary": [],
                                    "content": [],
                                },
                            },
                        }
                    )
                )
            if self.mode in ("partial", "conflict"):
                answer = {
                    "id": "answer",
                    "type": "agentMessage",
                    "text": "verified" if self.mode == "partial" else "different",
                }
                await ws.send(
                    json.dumps(
                        {
                            "method": "item/completed",
                            "params": {
                                "threadId": params["threadId"],
                                "turnId": "actual",
                                "item": answer,
                            },
                        }
                    )
                )
            await ws.close()
            return
        if method == "thread/read" and params.get("includeTurns"):
            self.reading.set()
            await self.release.wait()
            user = {
                "id": "native",
                "clientId": self.original["clientUserMessageId"],
                "type": "userMessage",
                "content": [{"type": "text", "text": "same", "text_elements": []}],
            }
            answer = {
                "type": "agentMessage",
                "id": "answer",
                "text": "verified",
                "private": "never share",
            }
            tid = self.original["threadId"]
            native = {
                "id": "actual",
                "itemsView": "full",
                "rootTurnId": "actual",
                "status": "completed",
                "items": [user, answer],
            }
            if self.mode.startswith("reasoning_"):
                native["items"].insert(
                    1,
                    {
                        "type": "reasoning",
                        "id": "r",
                        "summary": ["never share"],
                        "content": ["never share"],
                    },
                )
            turns = [native]
            if self.mode == "duplicate":
                turns.append({**native, "id": "other", "rootTurnId": "other"})
            elif self.mode == "wrong":
                user["clientId"] = "neighbour"
            elif self.mode == "wrong_thread":
                tid = "other"
            elif self.mode == "tool":
                native["items"].insert(1, {"id": "tool", "type": "fileChange"})
            elif self.mode == "open":
                native["status"] = "inProgress"
            await ws.send(
                json.dumps(
                    {"id": msg["id"], "result": {"thread": {"id": tid, "turns": turns}}}
                )
            )
            return
        await super().handle(ws, msg)


@pytest.mark.parametrize(
    "mode",
    [
        "lost",
        "reasoning_lost",
        "reasoning_partial",
        "reasoning_conflict",
        "prior_thread",
        "offline_device",
        "partial",
        "wrong",
        "duplicate",
        "wrong_thread",
        "tool",
        "open",
        "conflict",
        "lease",
        "revision",
        "restart",
        "submitted",
        "client_conflict",
        "turn_conflict",
        "prompt_conflict",
    ],
)
async def test_original_reply_is_recovered_without_repeating_turn_or_action(db, mode):
    host = LostStart(mode)
    await host.start()
    runner = None
    try:
        runner, _, sid, thread = await _started(db, host)
        async with db() as session:
            service = SessionService(WorkbenchRepository(session))
            if mode == "prior_thread":
                async with service.repo.transaction():
                    await service.repo.append_event(
                        session_id=sid,
                        kind="turn",
                        event_type="turn/accepted",
                        payload={
                            "thread_id": "prior",
                            "turn": {"id": "actual"},
                            "request_id": "prior",
                            "by": "user",
                        },
                    )
            original_choice = await default_choice(service, OWNER, sid)
            _, receipt = await service.accept_user_turn(
                sid, OWNER, "same", "client-1", model_choice=original_choice
            )
        assert await runner.run_once() == 1
        async with db() as session:
            service = SessionService(WorkbenchRepository(session))
            assert (await service.lookup_turn(OWNER, "client-1"))[
                "status"
            ] == "verification_required"
            with pytest.raises(StaleStateVersion):
                await platform_turn(service, sid, OWNER, "same", "client-2")
        if mode == "offline_device":
            async with db() as session:
                await session.execute(
                    text("update workbench_environments set status='offline'")
                )
                await session.commit()
        if mode == "restart":
            await runner._shutdown()
            runner = build_runner(
                db,
                publisher=RedisPublisher(None, "t"),
                runner_id="r1",
                poll_seconds=0.05,
            )
        boundary = len(host.requests)
        assert await runner.run_once() == 0
        assert runner.turn_lookup is not None
        await asyncio.wait_for(host.reading.wait(), timeout=4)
        async with db() as session:
            repo = WorkbenchRepository(session)
            async with repo.transaction():
                if mode == "lease":
                    await repo.release_leases(runner_id=runner.runner_id)
                    await session.execute(
                        text(
                            "update workbench_sandbox_leases set generation=gen_random_uuid(),expires_at=now()+interval '1 minute'"
                        )
                    )
                if mode == "submitted":
                    await session.execute(
                        text(
                            "update workbench_session_events set payload=payload-'command_id' "
                            "where session_id=:s and event_type='turn/requested'"
                        ),
                        {"s": sid},
                    )
                if mode == "revision":
                    await session.execute(
                        text(
                            "update workbench_sessions set state_version=state_version+1 where id=:s"
                        ),
                        {"s": sid},
                    )
        host.release.set()
        await asyncio.wait_for(runner.turn_lookup, timeout=5)
        async with db() as session:
            repo = WorkbenchRepository(session)
            service = SessionService(repo)
            progress = await service.lookup_turn(OWNER, "client-1")
            events = await repo.list_events(session_id=sid)
            if mode == "prompt_conflict":
                [rejected] = host.approval_decisions
                assert rejected["id"] == 912 and rejected["error"]["code"] == -32600
            if mode in ("prompt_conflict", "turn_conflict"):
                assert [
                    e["payload"]
                    for e in events
                    if e["type"] == "turn/identity_conflict"
                ] == [{}]
                assert not await session.scalar(
                    text("select count(*) from workbench_interactions")
                )
            answered = [e for e in events if e["type"] == "item/completed"]
            accepted = [e for e in events if e["type"] == "turn/accepted"]
            if mode == "prior_thread":
                assert accepted[0]["payload"]["request_id"] == "prior"
                accepted = accepted[1:]
            ok = mode in (
                "lost",
                "reasoning_lost",
                "reasoning_partial",
                "partial",
                "restart",
                "prior_thread",
                "offline_device",
            )
            assert len(accepted) == int(ok)
            if ok:
                assert (
                    progress["status"] == "finished" and progress["turn_id"] == "actual"
                )
                assert accepted[0]["payload"]["receipt_source"] == "thread_history"
                assert (
                    len(answered) == 1
                    and answered[0]["payload"]["item"]["text"] == "verified"
                )
                assert "never share" not in json.dumps(events, default=str)
                page = await _claim_history(
                    session, await repo.accepted_request(OWNER, "client-1"), None
                )
                assert page and page.acknowledgement == "received"
                assert len(page.items) == 1 and page.items[0].state == "check"
                assert page.items[0].recovered_at >= page.items[0].closed_at
                assert (
                    await service.accept_user_turn(
                        sid, OWNER, "same", "client-1", model_choice=original_choice
                    )
                )[1] == {**receipt, "_replay": True}
            else:
                assert progress["status"] == "verification_required"
                assert len(answered) == int(mode in ("conflict", "client_conflict"))
            assert not any(e["type"] == "thread/tokenUsage/updated" for e in events)
            assert (
                await session.execute(
                    text(
                        "select count(*) from workbench_commands where kind='turn.start'"
                    )
                )
            ).scalar_one() == 1
            assert (
                await session.execute(
                    text(
                        "select outcome,lookup_attempts,recovered_at is not null from workbench_turn_claims"
                    )
                )
            ).one() == ("check", 1, ok)
        assert [m["method"] for m in host.requests[boundary:]] == [
            "initialize",
            "thread/read",
        ]
        assert host.requests[-1]["params"] == {"threadId": thread, "includeTurns": True}
        assert sum(m["method"] == "turn/start" for m in host.requests) == 1
    finally:
        host.release.set()
        if runner:
            await runner._shutdown()
        await host.close()


async def test_unfinished_history_stops_after_three_reads_and_never_resends(db):
    host = LostStart("open")
    await host.start()
    runner = None
    try:
        runner, _, sid, _ = await _started(db, host)
        async with db() as session:
            await platform_turn(
                SessionService(WorkbenchRepository(session)),
                sid,
                OWNER,
                "same",
                "bounded",
            )
        assert await runner.run_once() == 1
        host.release.set()
        for number in range(1, 4):
            assert await runner.run_once() == 0
            lookup = runner.turn_lookup
            assert lookup is not None
            await asyncio.wait_for(lookup, timeout=5)
            assert await runner.run_once() == 0
            assert runner.turn_lookup is lookup
            async with db() as session, session.begin():
                row = (
                    await session.execute(
                        text(
                            "select lookup_attempts,lookup_after>now(),recovered_at,outcome from workbench_turn_claims"
                        )
                    )
                ).one()
                assert tuple(row) == (number, True, None, "check")
                await session.execute(
                    text(
                        "update workbench_turn_claims set lookup_after=now() - interval '1 second'"
                    )
                )
        assert await runner.run_once() == 0
        assert runner.turn_lookup is lookup
        assert sum(m["method"] == "turn/start" for m in host.requests) == 1
        assert (
            sum(
                m["method"] == "thread/read" and m["params"].get("includeTurns") is True
                for m in host.requests
            )
            == 3
        )
        async with db() as session:
            service = SessionService(WorkbenchRepository(session))
            assert (await service.lookup_turn(OWNER, "bounded"))[
                "status"
            ] == "verification_required"
    finally:
        host.release.set()
        if runner:
            await runner._shutdown()
        await host.close()
