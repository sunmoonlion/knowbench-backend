"""Owner pauses survive new transactions, heartbeat, stale control and late answers."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_commission_control_db import running
from test_workbench_ledger_db import OTHER, OWNER, handover, seed
from test_workbench_ledger_db import db as db
from test_workbench_reconnect_db import queue, waiting

from app.application.workbench.commission_control import (
    ScheduleRequest,
    change_schedule,
    snapshot,
    view,
)
from app.application.workbench.interactions import answer_interaction
from app.application.workbench.ledger import Ledger
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.models import InteractionPrompt
from app.domain.workbench.states import TaskState, WaitingReason
from app.infrastructure.workbench.repository import WorkbenchRepository


async def request(db, tid, action):
    async with db() as s:
        task = await WorkbenchRepository(s).get_task(tid)
        return ScheduleRequest(
            operation_id=uuid4(),
            snapshot=snapshot(task),
            revision=task["control_revision"],
            action=action,
        )


async def apply(db, tid, body, owner=OWNER):
    async with db() as s:
        return await change_schedule(WorkbenchRepository(s), tid, owner, body)


async def pending(db, tid):
    async with db() as s:
        return (
            await s.execute(
                text("""select kind,payload->>'control_revision' from workbench_commands c where c.status in ('pending','claimed')
          and (payload->>'task_id'=:tid or exists(select from workbench_interactions i where i.id::text=c.payload->>'interaction_id' and i.task_id::text=:tid))"""),
                {"tid": tid},
            )
        ).all()


@pytest.mark.parametrize("reason", [WaitingReason.DATA, WaitingReason.ENVIRONMENT])
async def test_heartbeat_and_ready_data_cannot_resume(db, reason):
    env, sb, sid, tid, attempt = await waiting(db, reason)
    pause = await request(db, tid, "pause")
    with pytest.raises(NotFound):
        await apply(db, tid, pause, OTHER)
    first, second = await asyncio.gather(apply(db, tid, pause), apply(db, tid, pause))
    assert first == second and first["paused"]
    assert not await queue(db, env)
    async with db() as s:
        repo = WorkbenchRepository(s)
        if reason is WaitingReason.DATA:
            assert await Ledger(repo).resume_data(tid)
        else:
            assert not await Ledger(repo).resume_environment(
                tid, session_id=sid, environment_id=env, control_revision=1
            )
        task = await repo.get_task(tid)
        assert task["current_step"] == 1
        assert (await view(repo, task, []))["paused"]
        assert not await repo.unsettled_tasks([sb])
    assert not await pending(db, tid)
    resume = await request(db, tid, "resume")
    assert not (await apply(db, tid, resume))["paused"]
    assert (await apply(db, tid, pause)) == first
    assert await pending(db, tid) == [
        ("task.drive" if reason is WaitingReason.DATA else "task.reconnect", "2")
    ]
    await apply(db, tid, await request(db, tid, "pause"))
    assert not await pending(db, tid)
    await apply(db, tid, resume)
    with pytest.raises(StaleStateVersion):
        await apply(db, tid, resume.model_copy(update={"operation_id": uuid4()}))
    async with db() as s:
        repo = WorkbenchRepository(s)
        assert (await repo.get_task(tid))["paused_at"]
        await Ledger(repo).request_cancel(tid, control="runtime", owner_actor_id=OWNER)
        task = await repo.get_task(tid)
        assert (
            task["state"] == "CANCELLED"
            and task["control_revision"] == 4
            and not task["paused_at"]
        )
    with pytest.raises(StaleStateVersion):
        await apply(db, tid, await request(db, tid, "resume"))
    assert not await pending(db, tid)


@pytest.mark.parametrize("mode", ["input", "native", "expired", "old-command"])
async def test_paused_answer_is_retained_but_not_delivered(db, mode):
    native = mode != "input"
    if native:
        tid, sid, attempt, _ = await running(db, bound=True)
    else:
        _, _, sid = await seed(db, kind="expert")
        async with db() as s:
            led = Ledger(WorkbenchRepository(s))
            tid = (await led.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
            await led.transition(tid, TaskState.VALIDATING)
            await led.transition(tid, TaskState.QUEUED)
            attempt = None
    async with db() as s:
        repo = WorkbenchRepository(s)
        it = await Ledger(repo).open_interaction(
            tid,
            kind="question" if native else "input",
            prompt=InteractionPrompt(
                title="年份",
                question="哪一年？",
                subject={
                    "request_id": "original-ask",
                    "threadId": "original-thread",
                    "turnId": "original-turn",
                    "native_binding": "binding",
                }
                if native
                else {},
            ),
            waiting_reason=WaitingReason.INPUT,
            attempt_id=attempt,
        )
        iid = it["interaction_id"]
    if mode != "old-command":
        await apply(db, tid, await request(db, tid, "pause"))
    async with db() as s:
        repo = WorkbenchRepository(s)
        response = {"answers": {"year": "2025"}}
        result = await answer_interaction(
            repo, iid, owner_actor_id=OWNER, token=it["token"], response=response
        )
        assert bool(result.get("paused")) == (mode != "old-command")
        assert (await repo.get_interaction(iid))["response"] == response
    if mode == "old-command":
        await apply(db, tid, await request(db, tid, "pause"))
    if mode == "expired":
        async with db() as s, s.begin():
            await s.execute(
                text(
                    "update workbench_interactions set expires_at=now()-interval '1 second' where id=:iid"
                ),
                {"iid": iid},
            )
    assert not await pending(db, tid)
    res = await apply(db, tid, await request(db, tid, "resume"))
    assert res["invalid_answers"] == ([iid] if mode == "expired" else [])
    assert await pending(db, tid) == (
        []
        if mode == "expired"
        else [("approval.respond" if native else "task.drive", "2")]
    )


@pytest.mark.parametrize("kind", ["question", "tool_approval"])
@pytest.mark.parametrize("claimed", [False, True])
async def test_live_original_turn_does_not_receive_an_answer_until_resume(
    db, kind, claimed, monkeypatch
):
    from test_workbench_runner_db import (
        FakeAppServer,
        _answer,
        _pending,
        _pump,
        _task_runtime_task,
        wait_for,
    )
    from test_workbench_runner_db import (
        seed as seed_runner,
    )

    from app.bootstrap.workbench import build_runner
    from app.domain.workbench.errors import InteractionRejected
    from app.infrastructure.workbench.publisher import RedisPublisher

    fake = FakeAppServer()
    await fake.start()
    runner = build_runner(
        db, publisher=RedisPublisher(None, "t"), runner_id="pause", poll_seconds=0.05
    )
    ask = kind == "question"
    try:
        _, sb, sid = await seed_runner(db, fake, kind="expert")
        await runner.run_once()
        tid = await _task_runtime_task(
            db, sid, "NEED_QUESTION" if ask else "NEED_APPROVAL", "control-0001"
        )
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                await repo.enqueue_command(
                    session_id=sid,
                    sandbox_id=sb,
                    kind="task.drive",
                    payload={"task_id": tid},
                )
        await _pump(runner)

        async def opened():
            return len(await _pending(db, sid, kind)) == 1

        assert await wait_for(opened)
        (it,) = await _pending(db, sid, kind)
        assert str(it["task_id"]) == tid
        response = (
            {"decision": "answer", "answer": {"answers": {"q1": "2023"}}}
            if ask
            else {"decision": "decline"}
        )
        if claimed:
            handle = runner.handle
            blocked = []

            async def pause_at_claim(cmd):
                if cmd["kind"] == "approval.respond" and not blocked:
                    blocked.append(cmd["id"])
                    await apply(db, tid, await request(db, tid, "pause"))
                await handle(cmd)

            monkeypatch.setattr(runner, "handle", pause_at_claim)
            await _answer(db, sb, sid, it, response)
        else:
            await apply(db, tid, await request(db, tid, "pause"))
            if ask:
                await _answer(db, sb, sid, it, response)
            else:
                with pytest.raises(InteractionRejected):
                    await _answer(db, sb, sid, it, {"decision": "accept"})
        await _pump(runner)
        assert (
            not fake.question_answers
            and not fake.approval_decisions
            and not await pending(db, tid)
        )
        async with db() as s:
            repo = WorkbenchRepository(s)
            control = await view(
                repo, await repo.get_task(tid), await repo.list_attempts(tid)
            )
            assert control["native_turn"] == "awaiting" and control["fees_pending"]
        resume = await request(db, tid, "resume")
        receipt = await apply(db, tid, resume)
        assert (
            receipt == await apply(db, tid, resume) and not receipt["invalid_answers"]
        )
        if claimed:
            async with db() as s:
                (cancelled,) = blocked
                assert (
                    await s.execute(
                        text(
                            "select dispatch_state,dispatched_at from workbench_commands where id=:id"
                        ),
                        {"id": cancelled},
                    )
                ).one() == ("cancelled", None)
        elif not ask:
            assert await opened()
            assert not fake.approval_decisions
            await _answer(db, sb, sid, it, {"decision": "decline"})
        await _pump(runner)

        async def received():
            return bool(fake.question_answers if ask else fake.approval_decisions)

        assert await wait_for(received)
        if ask:
            assert fake.question_answers == [{"answers": {"q1": {"answers": ["2023"]}}}]
        else:
            assert [
                (d.get("result") or {}).get("decision") for d in fake.approval_decisions
            ] == ["decline"]
    finally:
        await runner._shutdown()
        await fake.close()


@pytest.mark.parametrize("stage", ["before", "waiting", "approved", "expired"])
async def test_ordinary_steps_only_proceed_after_owner_resume(db, monkeypatch, stage):
    from test_business_actions_db import prepare_review
    from test_capabilities_db import OWNER as actor
    from test_capabilities_db import approval
    from test_formal_script_execution_db import mixed_expert
    from test_ordinary_expert_execution_db import selected_match
    from test_workbench_task_runtime_db import drive

    from app.application.workbench.action_delivery import ActionDelivery
    from app.domain.workbench.skill_execution import public_call

    _, expert, leaves, factory, _ = await mixed_expert(db, "success", early=True)
    refs = {expert.reference, *(v.reference for v in leaves)}
    async with selected_match(db, monkeypatch, expert, refs, actor, factory) as match:
        client, path, selected, runner, _, _ = match
        preview = await prepare_review(client, path, selected)
        done = await client.put(
            path + "/execution",
            json={
                "revision": 1,
                "resources": [{"scope_id": s["resource_id"]} for s in preview["steps"]],
                "preview_digest": preview["preview_digest"],
            },
        )
        assert done.status_code == 200
        tid = done.json()["task_id"]
        base = f"/api/workbench/tasks/{tid}"

        async def schedule(action):
            loaded = (await client.get(base + "/steps")).json()["control"]
            payload = {k: loaded[k] for k in ("revision", "snapshot")}
            return dict(**payload, operation_id=str(uuid4()), action=action)

        async def calls():
            async with db() as s:
                return [
                    c
                    for c in await WorkbenchRepository(s).list_task_calls(actor, tid)
                    if c["kind"] == "tool"
                ]

        async def waits():
            response = await client.get("/api/workbench/interactions?status=pending")
            assert response.status_code == 200
            return [
                i["interaction_id"]
                for i in response.json()["interactions"]
                if (i["where"].get("task") or {}).get("id") == tid
            ]

        if stage != "before":
            await drive(runner)
            (first,) = await calls()
            assert first["status"] == "awaiting_approval"
            assert await waits() == [first["interaction_id"]]
            endpoint = f"/api/workbench/capability-calls/{first['id']}/decision"
            answer = approval(first).model_dump(mode="json")
            if stage in ("approved", "expired"):

                async def hold(self, owner, call_id):
                    return public_call(await self.repo.capability_call(owner, call_id))

                with monkeypatch.context() as mp:
                    mp.setattr(ActionDelivery, "dispatch_approved", hold)
                    result = await client.post(endpoint, json=answer)
                    assert (
                        result.status_code == 200
                        and result.json()["status"] == "pending_dispatch"
                    )
        pause = await schedule("pause")
        before = await client.post(base + "/control", json=pause)
        assert before.status_code == 200 and before.json()["paused"]
        assert (
            await client.post(base + "/control", json=pause)
        ).json() == before.json()
        assert not await waits()
        assert (await client.post(base + "/control", json={})).status_code == 422
        if stage == "waiting":
            assert (await client.post(endpoint, json=answer)).status_code in (403, 409)
            original = await client.get(
                "/api/workbench/interactions/" + first["interaction_id"]
            )
            assert (
                original.status_code == 200
                and original.json()["interaction"]["status"] == "pending"
            )
        if stage in ("approved", "expired"):
            async with db() as s:
                repo = WorkbenchRepository(s)
                async with repo.transaction():
                    await s.execute(
                        text(
                            "update workbench_calls set updated_at=now()-interval '10 seconds' where id=:cid"
                        ),
                        {"cid": first["id"]},
                    )
                assert not await repo.pending_dispatches()
                result = await runner.capabilities(repo).delivery.dispatch_approved(
                    actor, first["id"]
                )
                assert result["status"] == "pending_dispatch"
            if stage == "expired":
                async with db() as s, s.begin():
                    await s.execute(
                        text(
                            "update workbench_interactions set expires_at=now()-interval '1 second' where id=:iid"
                        ),
                        {"iid": first["interaction_id"]},
                    )
        await drive(runner)
        assert not await pending(db, tid)
        if stage == "before":
            assert not await calls()
        else:
            assert (await calls())[0]["status"] == (
                "awaiting_approval" if stage == "waiting" else "pending_dispatch"
            )
        resume = await schedule("resume")
        result = await client.post(base + "/control", json=resume)
        assert result.status_code == 200 and not result.json()["paused"]
        if stage == "waiting":
            assert await waits() == [first["interaction_id"]]
            assert (await calls())[0]["status"] == "awaiting_approval"
        if stage in ("approved", "expired"):
            # The recovery scanner is a separate five-second job. Wait for
            # the next real poll and its receipt, not just the task driver.
            await asyncio.sleep(5.05)
        await drive(runner)
        if stage in ("approved", "expired"):
            assert runner.approved_actions
            await runner.approved_actions
            await runner.approval_recovery.drain()
            status = "succeeded" if stage == "approved" else "not_dispatched"
            assert (await calls())[0]["status"] == status
            assert (
                await client.post(base + "/control", json=resume)
            ).json() == result.json()
            assert len([c for c in await calls() if c["id"] == first["id"]]) == 1
        else:
            assert (await calls())[0]["status"] == "awaiting_approval"


async def test_resuming_the_native_thread_never_resumes_the_commission(db, monkeypatch):
    from test_workbench_runner_db import (
        FakeAppServer,
        _pending,
        _pump,
        _task_runtime_task,
        wait_for,
    )
    from test_workbench_runner_db import (
        seed as seed_runner,
    )

    from app.application.workbench import commission_control
    from app.bootstrap.workbench import build_runner
    from app.infrastructure.workbench.publisher import RedisPublisher

    fake = FakeAppServer()
    await fake.start()
    runner = build_runner(
        db,
        publisher=RedisPublisher(None, "test"),
        runner_id="resume-only",
        poll_seconds=0.05,
    )
    admitted = commission_control.admit_turn
    checked = []

    async def pause_before_send(
        repo, expected, thread, *, assignment, linked, uses_device, handshake
    ):
        if not checked:
            await apply(db, tid, await request(db, tid, "pause"))
        checked.append((expected, thread, assignment, linked, uses_device, handshake))
        return await admitted(
            repo,
            expected,
            thread,
            assignment=assignment,
            linked=linked,
            uses_device=uses_device,
            handshake=handshake,
        )

    monkeypatch.setattr(commission_control, "admit_turn", pause_before_send)
    try:
        _, sb, sid = await seed_runner(db, fake, kind="expert")
        await runner.run_once()
        tid = await _task_runtime_task(db, sid, "NEED_APPROVAL", "pause-between")
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                await repo.enqueue_command(
                    session_id=sid,
                    sandbox_id=sb,
                    kind="task.drive",
                    payload={"task_id": tid},
                )
        await _pump(runner)
        await runner.wait_drivers(timeout=5)
        ((expected, thread, _, _, _, _),) = checked
        link = runner.links[sb]
        assert link.client is not None
        await link.client.close()
        fake.restart()
        await link.ensure_connected()
        await link.ensure_thread(thread)
        assert any(
            req["method"] == "thread/resume" and req["params"]["threadId"] == thread
            for req in fake.requests
        )
        await _pump(runner)
        assert not [req for req in fake.requests if req["method"] == "turn/start"]
        async with db() as s:
            repo = WorkbenchRepository(s)
            t = await repo.get_task(tid)
            assert (
                t["paused_at"]
                and t["state"] == "QUEUED"
                and t["active_attempt_id"] is None
            )
            assert not float(t["budget"]["reserved"]) and not float(t["budget"]["used"])
            prior = await repo.get_attempt(expected[1])
            assert prior["failure_code"] == "paused_before_turn"
            assert "native_dispatch_revision" not in prior["refs"]
            assert "engine_use" not in prior["refs"]
        assert not await pending(db, tid)
        again = await request(db, tid, "resume")
        assert await apply(db, tid, again) == await apply(db, tid, again)
        await _pump(runner)

        async def ready():
            return len(await _pending(db, sid, "tool_approval")) == 1

        assert await wait_for(ready)
        assert len([r for r in fake.requests if r["method"] == "turn/start"]) == 1
        assert len(checked) == 2 and not fake.approval_decisions
        async with db() as s:
            repo = WorkbenchRepository(s)
            expected, thread, assignment, linked, uses_device, handshake = checked[1]
            dispatched = await repo.get_attempt(expected[1])
            assert dispatched["refs"]["native_dispatch_revision"] == 2
            from app.domain.workbench.engine_observation import EngineUse

            assert handshake is not None
            assert (
                dispatched["refs"]["engine_use"]
                == EngineUse(handshake, uses_device).record()
            )
            with pytest.raises(StaleStateVersion):
                await admitted(
                    repo,
                    expected,
                    thread,
                    assignment=assignment,
                    linked=linked,
                    uses_device=uses_device,
                    handshake=handshake,
                )
            await Ledger(repo).request_cancel(
                tid, control="runtime", owner_actor_id=OWNER
            )
        await _pump(runner)
    finally:
        await runner._shutdown()
        await fake.close()


@pytest.mark.parametrize(
    "early,withdraw", [(True, True), (True, False), (False, False)]
)
async def test_pause_after_claim_but_before_adapter_send(
    db, monkeypatch, early, withdraw
):
    from test_business_actions_db import prepare_review
    from test_capabilities_db import OWNER as actor
    from test_capabilities_db import approval
    from test_formal_script_execution_db import mixed_expert
    from test_ordinary_expert_execution_db import selected_match
    from test_workbench_task_runtime_db import drive

    from app.application.workbench.action_delivery import ActionDelivery

    _, expert, leaves, factory, _ = await mixed_expert(db, "success", early=True)
    refs = {expert.reference, *(v.reference for v in leaves)}
    async with selected_match(db, monkeypatch, expert, refs, actor, factory) as match:
        client, path, selected, runner, _, _ = match
        preview = await prepare_review(client, path, selected)
        target = preview["steps"][0]["business_approval"]["action_id"]
        done = await client.put(
            path + "/execution",
            json={
                "revision": 1,
                "resources": [{"scope_id": s["resource_id"]} for s in preview["steps"]],
                "preview_digest": preview["preview_digest"],
                "approved_actions": [target] if early else [],
            },
        )
        assert done.status_code == 200
        tid = done.json()["task_id"]

        async def tool():
            async with db() as s:
                calls = await WorkbenchRepository(s).list_task_calls(actor, tid)
                return next(c for c in calls if c["kind"] == "tool")

        if not early:
            await drive(runner)
            first = await tool()
        dispatch = ActionDelivery.send
        visited = []

        async def pause_before_wire(self, owner, call, *args, **kwargs):
            if str(call.get("task_id")) == tid and not visited:
                visited.append(call["id"])
                await apply(db, tid, await request(db, tid, "pause"), actor)
            return await dispatch(self, owner, call, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(ActionDelivery, "send", pause_before_wire)
            if early:
                await drive(runner)
            else:
                res = await client.post(
                    f"/api/workbench/capability-calls/{first['id']}/decision",
                    json=approval(first).model_dump(mode="json"),
                )
                assert res.status_code == 200
        saved = await tool()
        assert visited == [saved["id"]]
        assert saved["status"] == "pending_dispatch" and not saved["detail"].get(
            "result"
        )
        if withdraw:
            base = f"/api/workbench/tasks/{tid}/business-approvals"
            plan = (
                await client.post(
                    base + "/withdrawal-preview", json={"scope": "remaining"}
                )
            ).json()
            assert len(plan["items"]) == 1
            receipt = await client.put(base + "/withdrawal", json=plan["confirmation"])
            assert receipt.status_code == 200 and receipt.json()["revoked_count"] == 1
        async with db() as s:
            repo = WorkbenchRepository(s)
            svc = runner.capabilities(repo)
            assert (await svc.delivery.dispatch_approved(actor, saved["id"]))[
                "status"
            ] == "pending_dispatch"
        await apply(db, tid, await request(db, tid, "resume"), actor)
        async with db() as s:
            svc = runner.capabilities(WorkbenchRepository(s))
            for _ in range(2):
                result = await svc.delivery.dispatch_approved(actor, saved["id"])
                assert result["status"] == (
                    "not_dispatched" if withdraw else "succeeded"
                )
        assert (await tool())["id"] == saved["id"]


async def test_command_requires_original_task_and_explicit_numeric_revision(db):
    _, sb, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        tid = (await Ledger(repo).handover(handover(sid), owner_actor_id=OWNER))[
            "task_id"
        ]
        async with repo.transaction():
            with pytest.raises(StaleStateVersion):
                await repo.enqueue_command(
                    session_id=sid,
                    sandbox_id=sb,
                    kind="task.drive",
                    payload={"task_id": str(uuid4())},
                )
            cid = await repo.enqueue_command(
                session_id=sid,
                sandbox_id=sb,
                kind="task.drive",
                payload={"task_id": tid},
            )
            assert await repo.acquire_leases(runner_id="driver", ttl_seconds=30) == [sb]
            for change in (
                "payload-'control_revision'",
                """jsonb_set(payload,'{control_revision}',to_jsonb('0'::text))""",
                """jsonb_set(payload,'{control_revision}','1')""",
                """jsonb_set(payload,'{control_revision}','null')""",
            ):
                await s.execute(
                    text(
                        f"update workbench_commands set payload={change} where id=:cid"
                    ),
                    {"cid": cid},
                )
                assert await repo.claim_commands(claimed_by="driver") == []
            await s.execute(
                text(
                    "update workbench_commands set payload=jsonb_set(payload,'{control_revision}','0') where id=:cid"
                ),
                {"cid": cid},
            )
            [command] = await repo.claim_commands(claimed_by="driver")
            assert command["id"] == cid


async def test_old_probe_cannot_resume_after_pause_and_continue(db):
    from unittest.mock import AsyncMock

    from app.bootstrap.workbench import build_runner
    from app.infrastructure.workbench.publisher import RedisPublisher

    env, _, sid, tid, _ = await waiting(db)
    runner = build_runner(db, publisher=RedisPublisher(None, "test"), runner_id="probe")
    link = AsyncMock()
    async with db() as s:
        session = await WorkbenchRepository(s).get_session(sid)

    async def answer(method, *args, **kwargs):
        if method == "environment/info":
            return {}
        assert method == "environment/status"
        await apply(db, tid, await request(db, tid, "pause"))
        await apply(db, tid, await request(db, tid, "resume"))
        return {"status": "ready"}

    client = link.ensure_connected.return_value
    client.request.side_effect = answer
    probe = {"task_id": tid, "environment_id": env, "control_revision": 0}
    await runner._reconnect_task(probe, session, link)
    assert await pending(db, tid) == [("task.reconnect", "2")]
    await runner._reconnect_task(probe, session, link)
    assert client.request.await_count == 2
    async with db() as s:
        assert (await WorkbenchRepository(s).get_task(tid))["state"] == "WAITING"
    client.request.side_effect = None
    client.request.return_value = {"status": "ready"}
    await runner._reconnect_task({**probe, "control_revision": 2}, session, link)
    assert [p for p in await pending(db, tid) if p[0] == "task.drive"] == [
        ("task.drive", "2")
    ]
