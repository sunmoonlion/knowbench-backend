"""End to end through the browser contract, native websocket and real ledger."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from test_workbench_routes import make_client as make_client
from test_workbench_runner_db import (
    FakeAppServer,
    _answer,
    _pending,
    _pump,
    _started,
    _task_runtime_task,
    wait_for,
)

from app.infrastructure.workbench.repository import WorkbenchRepository


async def _next(db, sid, tail):
    async with asyncio.timeout(6):
        while True:
            items = await _pending(db, sid, "tool_approval")
            if items:
                [it] = items
                assert it["prompt"]["subject"]["command"].endswith("/" + tail)
                return it
            await asyncio.sleep(0.04)


async def _decide(db, runner, http, sid, it, *, remember=False, decision="accept"):
    async with db() as s:
        token = await WorkbenchRepository(s).interaction_token(
            session_id=sid, interaction_id=str(it["id"])
        )
    body = {
        "decision": decision,
        "token": token,
        "target_state_version": it["target_state_version"],
        "subject_digest": it["subject_digest"],
    }
    if remember:
        body["task_permission_digest"] = it["prompt"]["subject"]["task_permission"][
            "digest"
        ]
    path = f"/api/workbench/interactions/{it['id']}/respond"
    r = await http.post(path, json=body)
    assert r.status_code == 200, r.text
    await _pump(runner, 3)


async def test_grant_history_two_permissions_one_time_revoke_and_end(db, make_client):
    host = FakeAppServer()
    await host.start()
    runner, _, sid, _ = await _started(db, host, kind="expert")
    try:
        task = await _task_runtime_task(db, sid, "SCOPED_SERIES", "grants-series")
        await _pump(runner)
        url = f"/api/workbench/tasks/{task}/native-permissions"
        async with make_client(str(uuid4())) as stranger:
            assert (await stranger.get(url)).status_code == 404
        async with make_client(OWNER) as http:

            async def listing(count):
                r = await http.get(url)
                assert r.status_code == 200, r.text
                page = r.json()
                assert page["count"] == len(page["active"]) == count
                return page

            async def revoke(ids, status=200):
                r = await http.post(url + "/revoke", json={"grant_ids": ids})
                assert r.status_code == status, r.text
                return r.json()

            x = await _next(db, sid, "x")
            await listing(0)
            await _decide(db, runner, http, sid, x, remember=True)
            y = await _next(
                db, sid, "y"
            )  # same x already reused, different last argument asks
            assert len(host.approval_decisions) == 2
            assert (await listing(1))["active"][0]["id"] == str(x["id"])
            await _decide(db, runner, http, sid, y, remember=True)
            z = await _next(db, sid, "z")
            assert {row["id"] for row in (await listing(2))["active"]} == {
                str(x["id"]),
                str(y["id"]),
            }
            await revoke([str(x["id"]), str(uuid4())], 404)
            await listing(2)
            for _ in range(2):
                page = await revoke([str(x["id"])])
                assert [g["id"] for g in page["active"]] == [str(y["id"])]
            await _decide(db, runner, http, sid, z)
            again = await _next(db, sid, "x")
            await listing(1)
            await _decide(db, runner, http, sid, again, remember=True)
            pending = await _next(db, sid, "z")
            ids = [g["id"] for g in (await listing(2))["active"]]
            page = await revoke(ids)
            assert page["count"] == 0 and len(page["history"]) == 3
            assert all(row["revoked_at"] for row in page["history"])
            await _decide(db, runner, http, sid, pending)
            final = await _next(db, sid, "y")
            await _decide(db, runner, http, sid, final, remember=True)
            stop = await _next(db, sid, "z")
            await listing(1)
            await _decide(db, runner, http, sid, stop, decision="cancel")
            await runner.wait_drivers(timeout=5)
            history = (await listing(0))["history"]
            assert len(history) == 4 and history[0]["expired_at"]
            await revoke([str(final["id"])], 409)
        async with db() as s:
            approvals = await WorkbenchRepository(s).list_approvals(task_id=task)
            assert (
                len(approvals) == 8
                and sum(a["source"] == "task_grant" for a in approvals) == 1
            )
            assert all(
                a["sent_at"] and a["resolved_at"] and a["dispatch_at"]
                for a in approvals
            )
            assert (
                approvals[0]["outcome"] == "completed"
                and approvals[-1]["outcome"] is None
            )
            assert (
                await s.scalar(
                    text(
                        "select count(*) from workbench_session_events where event_type='approval/revoked'"
                    )
                )
                == 2
            )
    finally:
        await runner._shutdown()
        await host.close()


@pytest.mark.parametrize("tamper", ["binding", "response", "interaction"])
async def test_pending_native_answer_cannot_be_redirected(db, tamper):
    fake = FakeAppServer()
    await fake.start()
    runner, sb, sid, _ = await _started(db, fake, kind="expert")
    try:
        await _task_runtime_task(db, sid, "NEED_APPROVAL_TWICE SCOPED", "bound-request")
        await _pump(runner)
        it = await _next(db, sid, "x")
        await _answer(db, sb, sid, it, {"decision": "decline"})
        async with db() as s:
            row = (
                (
                    await s.execute(
                        text(
                            "select * from workbench_commands where kind='approval.respond'"
                        )
                    )
                )
                .mappings()
                .one()
            )
            cmd = {
                **row,
                "session_id": sid,
                "sandbox_id": sb,
                "lease_generation": runner.links[sb].generation,
            }
        payload = dict(cmd["payload"])
        if tamper == "binding":
            payload["native_binding"] = "old-channel"
        elif tamper == "response":
            payload["response"] = {"decision": "accept"}
        else:
            payload["interaction_id"] = str(uuid4())
        from app.domain.workbench.errors import NotFound

        with pytest.raises(
            (RuntimeError, NotFound),
            match="Original request|Original answer|interaction not found",
        ):
            await runner.handle({**cmd, "payload": payload})
        assert not fake.approval_decisions
        await _pump(runner)
        assert fake.approval_decisions[0]["result"] == {"decision": "decline"}
        next_item = await _next(db, sid, "x")
        assert "task_permission" not in next_item["prompt"]["subject"]
        await _answer(db, sb, sid, next_item, {"decision": "cancel"})
        await _pump(runner)
    finally:
        await runner._shutdown()
        await fake.close()


async def test_withdrawal_before_socket_write_blocks_grant_reuse(db, monkeypatch):
    from app.application.workbench.native_grants import native_permissions

    fake = FakeAppServer()
    await fake.start()
    runner, sb, sid, _ = await _started(db, fake, kind="expert")
    link = runner.links[sb]
    original = link.client.respond
    try:
        task = await _task_runtime_task(
            db, sid, "NEED_APPROVAL_TWICE SCOPED", "before-write"
        )
        await _pump(runner)
        it = await _next(db, sid, "x")

        async def revoke_before_second(rid, result, **kwargs):
            if fake.approval_decisions:
                async with db() as s:
                    page = await native_permissions(
                        WorkbenchRepository(s), task, OWNER, revoke=[str(it["id"])]
                    )
                    assert page["count"] == 0
            await original(rid, result, **kwargs)

        monkeypatch.setattr(link.client, "respond", revoke_before_second)
        await _answer(
            db,
            sb,
            sid,
            it,
            {
                "decision": "accept",
                "task_permission_digest": it["prompt"]["subject"]["task_permission"][
                    "digest"
                ],
            },
        )
        await _pump(runner)

        async def received():
            return len(fake.approval_decisions) == 2

        assert await wait_for(received)
        assert fake.approval_decisions[0]["result"] == {"decision": "accept"}
        assert "error" in fake.approval_decisions[1]
        async with db() as s:
            first, second = await WorkbenchRepository(s).list_approvals(task_id=task)
            assert first["resolved_at"] and first["outcome"] == "completed"
            assert (
                second["source"] == "task_grant"
                and not second["dispatch_at"]
                and not second["sent_at"]
                and not second["resolved_at"]
            )
    finally:
        await runner._shutdown()
        await fake.close()


async def test_changed_file_before_decision_not_consumed(db):
    from app.domain.workbench.errors import StaleStateVersion

    fake = FakeAppServer()
    await fake.start()
    runner, sb, sid, thread = await _started(db, fake)
    try:
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                await repo.enqueue_command(
                    session_id=sid,
                    sandbox_id=sb,
                    kind="turn.start",
                    payload={
                        "text": "NEED_FILE_APPROVAL",
                        "request_id": str(uuid4()),
                        "by": "user",
                    },
                )
        await _pump(runner)
        [it] = await _pending(db, sid, "tool_approval")
        proposal = it["prompt"]["subject"]
        assert proposal["changes"][0]["diff"] == "planned output"
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                await repo.append_event(
                    session_id=sid,
                    kind="item",
                    event_type="item/fileChange/patchUpdated",
                    payload={
                        "threadId": thread,
                        "turnId": proposal["turnId"],
                        "itemId": proposal["itemId"],
                        "changes": [
                            {
                                "kind": {"type": "add"},
                                "path": proposal["changes"][0]["path"],
                                "diff": "other text",
                            }
                        ],
                    },
                )
        with pytest.raises(StaleStateVersion):
            await _answer(db, sb, sid, it, {"decision": "accept"})
        assert (
            len(await _pending(db, sid, "tool_approval")) == 1
            and fake.approval_decisions == []
        )
        await _answer(db, sb, sid, it, {"decision": "decline"})
        await _pump(runner)
        assert fake.approval_decisions[0]["result"] == {"decision": "decline"}
    finally:
        await runner._shutdown()
        await fake.close()
