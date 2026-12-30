"""A replacement thread can reuse a native turn number in the same session."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from test_workbench_runner_db import FakeAppServer, _close, _started, turn_completed
from turn_model_fixture import platform_turn

from app.application.workbench.session_service import SessionService
from app.domain.workbench.errors import StaleStateVersion
from app.infrastructure.workbench.repository import WorkbenchRepository


class RestartedServer(FakeAppServer):
    async def handle(self, ws, msg):
        if msg["method"] != "turn/start":
            return await super().handle(ws, msg)
        await ws.send(json.dumps({"id": msg["id"], "result": {"turn": {"id": "one"}}}))
        thread = msg["params"]["threadId"]
        await ws.send(
            json.dumps(
                {
                    "method": "turn/started",
                    "params": {"threadId": thread, "turn": {"id": "one"}},
                }
            )
        )


@pytest.mark.parametrize("completed", [False, True])
async def test_old_stop_and_completion_never_follow_replaced_thread(db, completed):
    host = RestartedServer()
    await host.start()
    runner, sb, sid, original = await _started(db, host)
    try:

        async def start(request):
            async with db() as conn:
                await platform_turn(
                    SessionService(WorkbenchRepository(conn)),
                    sid,
                    OWNER,
                    "same",
                    request,
                )
            assert await runner.run_once() == 1

        await start("old")
        link = runner.links[sb]
        if completed:
            await link.on_notification(
                "turn/completed",
                {"threadId": original, "turn": {"id": "one", "status": "completed"}},
            )
            assert await turn_completed(db, sid)
        await link.client.close()
        host.wipe()
        # Explicitly restore a different thread to exercise a reused native id.
        # Losing the original store can no longer cause this switch on its own.
        restored = str(uuid4())
        host.disk.add(restored)
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            async with repo.transaction():
                await repo.set_session_thread(sid, restored)
        await start("new")
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            service = SessionService(repo)
            current = (await repo.get_session(sid))["thread_id"]
            assert current and current != original

            async def stop(request):
                return await service.interrupt_user_turn(
                    sid, OWNER, "one", request_id=request, operation_id=str(uuid4())
                )

            if completed:
                assert (await stop("old"))["status"] == "finished"
            else:
                with pytest.raises(StaleStateVersion):
                    await stop("old")
                assert (await service.lookup_turn(OWNER, "old"))[
                    "status"
                ] == "verification_required"
            assert not await conn.scalar(
                text("SELECT count(*) FROM workbench_turn_stops")
            )
            assert (await service.lookup_turn(OWNER, "new"))["status"] == "started"
            assert (await repo.work_change_state(sid, lock=False))["busy"]
            assert (await stop("new"))["status"] == "pending"
        assert await runner.run_once() == 1
        assert [
            m["params"] for m in host.requests if m["method"] == "turn/interrupt"
        ] == [{"threadId": current, "turnId": "one"}]
        assert sum(m["method"] == "turn/start" for m in host.requests) == 2
    finally:
        await _close(runner)
        await host.close()


@pytest.mark.parametrize("completed", [False, True])
async def test_tool_requires_acceptance_on_the_observed_thread(db, completed):
    from test_capabilities_db import prepared, service
    from tool_invocation_support import observe_capability_call

    from app.domain.workbench.errors import Forbidden

    sid, _, key, token, remote = await prepared(db)
    args = {"to": "person@example.test"}
    async with db() as conn:
        repo = WorkbenchRepository(conn)
        svc = service(repo, remote)
        old = await observe_capability_call(svc, sid, key, args, call_id="same")
        turn = old["x-codex-turn-metadata"]["turn_id"]
        thread = "replacement"
        meta = {
            **old,
            "threadId": thread,
            "x-codex-turn-metadata": {"thread_id": thread, "turn_id": turn},
        }
        async with repo.transaction():
            if completed:
                await repo.append_event(
                    session_id=sid,
                    kind="turn",
                    event_type="turn/completed",
                    payload={
                        "threadId": old["threadId"],
                        "turn": {"id": turn, "status": "completed"},
                    },
                )
            await repo.set_session_thread(sid, thread)
            await repo.append_event(
                session_id=sid,
                kind="item",
                event_type="item/started",
                payload={
                    "threadId": thread,
                    "turnId": turn,
                    "item": {
                        "id": "same",
                        "type": "mcpToolCall",
                        "tool": key,
                        "server": "sunmoon_capabilities",
                        "arguments": args,
                    },
                },
            )
        if not completed:
            with pytest.raises(Forbidden):
                await svc.gateway.verify_invocation(
                    sid, token, key, args, meta, observe_seconds=0
                )
        async with repo.transaction():
            await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/accepted",
                payload={"by": "user", "thread_id": thread, "turn": {"id": turn}},
            )
        invocation = await svc.gateway.verify_invocation(
            sid, token, key, args, meta, observe_seconds=0
        )
        assert invocation.thread_id == thread
        assert not remote.calls and not await repo.capability_calls(OWNER, sid)


@pytest.mark.parametrize("completed", [False, True])
async def test_missing_history_never_silently_changes_thread(db, completed):
    host = RestartedServer()
    await host.start()
    runner, sb, sid, original = await _started(db, host)
    try:

        async def send(request):
            async with db() as conn:
                await platform_turn(
                    SessionService(WorkbenchRepository(conn)),
                    sid,
                    OWNER,
                    "question",
                    request,
                )
            assert await runner.run_once() == 1

        await send("first")
        link = runner.links[sb]
        if completed:
            await link.on_notification(
                "turn/completed",
                {"threadId": original, "turn": {"id": "one", "status": "completed"}},
            )
            assert await turn_completed(db, sid)
        await link.client.close()
        host.wipe()
        await send("followup")
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            service = SessionService(repo)
            assert (await repo.get_session(sid))["thread_id"] == original
            assert (await service.lookup_turn(OWNER, "followup"))[
                "status"
            ] == "cancelled"
            events = await repo.list_events(session_id=sid)
            assert [
                e["payload"]["reason"] for e in events if e["type"] == "turn/cancelled"
            ] == ["history_unavailable"]
            assert any(
                e["type"] == "turn/accepted" and e["payload"]["request_id"] == "first"
                for e in events
            )
        assert sum(m["method"] == "turn/start" for m in host.requests) == 1
        assert sum(m["method"] == "thread/start" for m in host.requests) == 1
    finally:
        await _close(runner)
        await host.close()


async def test_version_change_after_dispatch_preserves_original_receipt_and_stop(db):
    from app.domain.workbench.engine_release import (
        CODEX_VERSION,
        ENGINE_REVISION,
        LINK_VERSION,
    )

    class ChangeAfterDelivery(RestartedServer):
        async def handle(self, ws, msg):
            if msg["method"] == "turn/start":
                async with db() as conn:
                    await conn.execute(
                        text(
                            "UPDATE workbench_environments SET codex_version='0.155.1'"
                        )
                    )
                    await conn.commit()
            await super().handle(ws, msg)

    host = ChangeAfterDelivery()
    await host.start()
    runner, _, sid, original = await _started(db, host)
    request = "receipt-after-release"
    try:
        async with db() as conn:
            await platform_turn(
                SessionService(WorkbenchRepository(conn)),
                sid,
                OWNER,
                "question",
                request,
            )
        assert await runner.run_once() == 1
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            service = SessionService(repo)
            assert (await service.lookup_turn(OWNER, request))["status"] == "started"
            evidence = await conn.scalar(
                text(
                    "SELECT engine_use FROM workbench_turn_claims WHERE request_id=:request"
                ),
                {"request": request},
            )
            assert evidence.pop("handshake_at")
            assert evidence == {
                "thread": original,
                "codex": CODEX_VERSION,
                "release": ENGINE_REVISION,
                "link": LINK_VERSION,
            }
            stop = await service.interrupt_user_turn(
                sid, OWNER, "one", request_id=request, operation_id=str(uuid4())
            )
            assert stop["status"] == "pending"
        assert await runner.run_once() == 1
        assert [
            m["params"] for m in host.requests if m["method"] == "turn/interrupt"
        ] == [{"threadId": original, "turnId": "one"}]
        assert sum(m["method"] == "turn/start" for m in host.requests) == 1
    finally:
        await _close(runner)
        await host.close()
