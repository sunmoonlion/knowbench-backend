"""New work must use the requested provider, including after a tool reload."""

import json
from uuid import uuid4

import pytest
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from test_workbench_runner_db import TOKEN, FakeAppServer, _close, _started
from turn_model_fixture import platform_turn

from app.application.workbench.session_service import SessionService
from app.bootstrap.workbench import build_runner
from app.infrastructure.workbench.publisher import RedisPublisher
from app.infrastructure.workbench.repository import WorkbenchRepository


class ChangedRoute(FakeAppServer):
    change = "provider"
    at = "start"
    resumes = 0

    async def handle(self, ws, msg):
        if msg["method"] not in {"thread/start", "thread/resume"}:
            return await super().handle(ws, msg)
        if msg["method"] == "thread/start":
            stage = "start"
            tid = str(uuid4())
            self.disk.add(tid)
        else:
            self.resumes += 1
            stage = "resume" if self.resumes == 1 else "reload"
            tid = msg["params"]["threadId"]
        self.live.add(tid)
        thread = {"id": tid, "modelProvider": "kimi", "model": "kimi-k3"}
        result = {"thread": thread, "model": "kimi-k3", "modelProvider": "kimi"}
        if self.at == stage:
            if self.change == "provider":
                result["modelProvider"] = thread["modelProvider"] = "other"
            elif self.change == "missing":
                result.pop("modelProvider")
            elif self.change == "nested":
                thread["modelProvider"] = "other"
            else:
                result["model"] = thread["model"] = "changed"
        await ws.send(json.dumps({"id": msg["id"], "result": result}))


@pytest.mark.parametrize("change", ["provider", "nested", "missing", "model"])
async def test_first_question_never_leaves_on_a_changed_route(db, change):
    fake = ChangedRoute()
    fake.change = change
    await fake.start()
    runner = build_runner(db, publisher=RedisPublisher(None, "test"), runner_id="test")
    rid = str(uuid4())
    try:
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            async with repo.transaction():
                await repo.register_sandbox(
                    owner_actor_id=OWNER,
                    app_server_url=f"ws://127.0.0.1:{fake.port}",
                    token_ref=f"inline:{TOKEN}",
                    codex_version="0.170.0",
                )
            session, receipt = await platform_turn(
                SessionService(repo), None, OWNER, "sample", rid, first_kind="chat"
            )
        assert await runner.run_once() == 1
        assert [r["method"] for r in fake.requests] == ["initialize", "thread/start"]
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            assert (await repo.get_session(str(session["id"])))["thread_id"] is None
            _, replay = await platform_turn(
                SessionService(repo), None, OWNER, "sample", rid, first_kind="chat"
            )
            assert replay["command_id"] == receipt["command_id"]
        assert not await runner.run_once()
        assert not any(r["method"] == "turn/start" for r in fake.requests)
    finally:
        await _close(runner)
        await fake.close()


@pytest.mark.parametrize("stage", ["resume", "reload"])
async def test_changed_provider_on_reconnect_blocks_new_turn_on_original_thread(
    db, stage
):
    fake = ChangedRoute()
    fake.at = stage
    await fake.start()
    runner, sb, sid, thread = await _started(db, fake)
    try:
        await runner.links[sb].client.close()
        fake.restart()
        async with db() as conn:
            await platform_turn(
                SessionService(WorkbenchRepository(conn)),
                sid,
                OWNER,
                "after restart",
                "original",
            )
        assert await runner.run_once() == 1
        assert fake.resumes == (1 if stage == "resume" else 2)
        assert not any(r["method"] == "turn/start" for r in fake.requests)
        assert thread not in runner.links[sb].live_threads
        assert not await runner.run_once()
        async with db() as conn:
            repo = WorkbenchRepository(conn)
            assert (await repo.get_session(sid))["thread_id"] == thread
            assert not await repo.list_record_events(
                session_id=sid, types=("turn/accepted",)
            )
    finally:
        await _close(runner)
        await fake.close()


async def test_original_turn_can_still_be_stopped_without_enabling_dispatch(db):
    fake = ChangedRoute()
    fake.at = "resume"
    await fake.start()
    runner, sb, _, thread = await _started(db, fake)
    try:
        link = runner.links[sb]
        await link.client.close()
        fake.restart()
        fake.in_progress[thread] = "earlier"
        assert await link.interrupt(thread, "earlier") == "earlier"
        assert thread not in link.live_threads
        assert not fake.in_progress
        assert [
            r["params"] for r in fake.requests if r["method"] == "turn/interrupt"
        ] == [{"threadId": thread, "turnId": "earlier"}]
        assert not any(r["method"] == "turn/start" for r in fake.requests)
    finally:
        await _close(runner)
        await fake.close()
