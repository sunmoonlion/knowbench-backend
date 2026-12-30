"""The socket must identify the pinned runtime before any work or history read."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from test_dispatch_renewal_db import question
from test_turn_history_db import LostStart
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from test_workbench_runner_db import RedisPublisher, _started, build_runner
from turn_model_fixture import platform_turn

from app.application.workbench.session_service import SessionService
from app.infrastructure.workbench.app_server_client import AppServerClient
from app.infrastructure.workbench.repository import WorkbenchRepository


class SwitchedRuntime(LostStart):
    def __init__(self):
        super().__init__("lost")
        self.old = False

    async def handle(self, ws, msg):
        if msg["method"] == "initialize" and self.old:
            await ws.send(
                json.dumps(
                    {"id": msg["id"], "result": {"userAgent": "test/0.155.1 (Linux)"}}
                )
            )
            return
        await super().handle(ws, msg)


async def test_incompatible_process_never_receives_first_question(db):
    host = SwitchedRuntime()
    host.old = True
    await host.start()
    runner = build_runner(db, publisher=RedisPublisher(None, "t"), runner_id="pin")
    try:
        await question(db, host)
        assert await runner.run_once() == 1
        assert [m["method"] for m in host.requests] == ["initialize"]
        pulse = runner.engine_pulse()
        assert (
            pulse.rejected == 1
            and pulse.versions == ("0.155.1",)
            and pulse.connections == 0
        )
        async with db() as conn:
            assert (
                await conn.scalar(
                    text(
                        "select count(*) from workbench_sessions where thread_id is not null"
                    )
                )
                == 0
            )
            assert await conn.scalar(text("select count(*) from workbench_calls")) == 0
            state = await conn.execute(
                text(
                    "select dispatch_state, payload->>'request_id' from workbench_commands"
                )
            )
            phase, request_id = state.one()
            assert phase == "cancelled"
            assert (
                await conn.scalar(
                    text(
                        "SELECT payload->>'reason' FROM workbench_session_events WHERE event_type='turn/cancelled'"
                    )
                )
                == "engine_unverified"
            )
            receipt = await SessionService(WorkbenchRepository(conn)).lookup_turn(
                OWNER, request_id
            )
            assert receipt["status"] == "cancelled" and not receipt["turn_id"]
        host.old = False
        assert await runner.run_once() == 0
        assert [m["method"] for m in host.requests] == ["initialize"]
    finally:
        await runner._shutdown()
        await host.close()


async def test_changed_process_cannot_confirm_old_result_and_compatible_read_recovers(
    db,
):
    host = SwitchedRuntime()
    await host.start()
    runner, _, sid, _ = await _started(db, host)
    try:
        async with db() as conn:
            await platform_turn(
                SessionService(WorkbenchRepository(conn)),
                sid,
                OWNER,
                "same",
                "client-1",
            )
        assert await runner.run_once() == 1
        host.old = True
        host.release.set()
        first = len(host.requests)
        assert await runner.run_once() == 0
        await asyncio.wait_for(runner.turn_lookup, 5)
        assert [m["method"] for m in host.requests[first:]] == ["initialize"]
        async with db() as conn:
            service = SessionService(WorkbenchRepository(conn))
            assert (await service.lookup_turn(OWNER, "client-1"))[
                "status"
            ] == "verification_required"
            async with service.repo.transaction():
                await conn.execute(
                    text(
                        "update workbench_turn_claims set lookup_after=now() where lookup_attempts=1"
                    )
                )
        host.old = False
        assert await runner.run_once() == 0
        await asyncio.wait_for(runner.turn_lookup, 5)
        assert [m["method"] for m in host.requests[first:]] == [
            "initialize",
            "initialize",
            "thread/read",
        ]
        assert [m["method"] for m in host.requests].count("turn/start") == 1
        assert all(
            frame["params"]["capabilities"] == {"experimentalApi": False}
            for frame in host.requests[first:]
            if frame["method"] == "initialize"
        )
        async with db() as conn:
            row = await SessionService(WorkbenchRepository(conn)).lookup_turn(
                OWNER, "client-1"
            )
            assert row["status"] == "finished" and row["turn_id"] == "actual"
    finally:
        await runner._shutdown()
        await host.close()


@pytest.mark.parametrize(
    "info", [{}, None, "test/0.170.0", {"userAgent": "test/0.170.00"}]
)
async def test_unverified_handshake_does_not_deliver_callbacks(info):
    from websockets.asyncio.server import serve

    methods = []
    early = asyncio.Event()
    release = asyncio.Event()

    async def server(ws):
        msg = json.loads(await ws.recv())
        methods.append(msg["method"])
        early.set()
        await release.wait()
        await ws.send(json.dumps({"method": "turn/completed", "params": {}}))
        await ws.send(
            json.dumps(
                {"id": "early", "method": "item/commandExecution/requestApproval"}
            )
        )
        await ws.send(json.dumps({"id": msg["id"], "result": info}))
        async for raw in ws:
            methods.append(json.loads(raw))

    notify, ask = AsyncMock(), AsyncMock()
    async with serve(server, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        client = AppServerClient(
            f"ws://127.0.0.1:{port}",
            "test",
            on_notification=notify,
            on_server_request=ask,
        )
        handshake = asyncio.create_task(client.connect())
        try:
            await asyncio.wait_for(early.wait(), 2)
            assert not client.connected
            with pytest.raises(ConnectionError):
                await client.request("thread/read", {"threadId": "private"})
            with pytest.raises(ConnectionError):
                await client.notify("thread/updated")
            dispatch = AsyncMock()
            with pytest.raises(ConnectionError, match="reply channel disconnected"):
                await client.respond(
                    "early", {"decision": "accept"}, before_reply=dispatch
                )
            dispatch.assert_not_awaited()
            release.set()
            with pytest.raises(ConnectionError, match="Codex version"):
                await asyncio.wait_for(handshake, 3)
            assert client.closed.is_set() and not client.connected
            assert client.handshake is not None and not client.handshake.accepted
        finally:
            release.set()
            await client.close()
            await asyncio.gather(handshake, return_exceptions=True)
    notify.assert_not_called()
    ask.assert_not_called()
    assert len(methods) == 2 and methods[0] == "initialize"
    assert methods[1]["id"] == "early" and methods[1]["error"]["code"] == -32600
