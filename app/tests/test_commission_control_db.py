"""A cancellation and the exact stop command must commit or roll back together."""

import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import OTHER, OWNER, handover, seed
from test_workbench_ledger_db import db as db

from app.application.workbench import commission_control as control
from app.application.workbench.ledger import Ledger
from app.application.workbench.method_tools import bind_turn
from app.domain.workbench.ai_roles import NO_AI
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.states import TaskState
from app.infrastructure.workbench.repository import WorkbenchRepository


async def running(db, *, bound):
    _, sb, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        async with repo.transaction():
            await repo.set_session_thread(sid, "original-thread")
        task_id = (await led.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await led.transition(task_id, TaskState.VALIDATING)
        await led.transition(task_id, TaskState.QUEUED)
        attempt = (
            await led.open_attempt(
                task_id,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="first",
                step_version="1",
            )
        )["attempt_id"]
        if bound:
            assert await bind_turn(
                repo, (task_id, attempt), "original-thread", "original-turn"
            )
        async with repo.transaction():
            await repo.enqueue_command(
                session_id=sid,
                sandbox_id=sb,
                kind="task.drive",
                payload={"task_id": task_id},
            )
        task = await repo.get_task(task_id)
        shown = await control.view(repo, task, [])
        assert not shown["paused"]
        request = control.CancelRequest(
            operation_id=uuid4(),
            action="cancel",
            revision=shown["revision"],
            snapshot=shown["snapshot"],
        )
        return task_id, sid, attempt, request


async def test_cancel_rollback_race_and_late_receipt(db, monkeypatch):
    task_id, sid, attempt, body = await running(db, bound=True)
    _, other_sandbox, other_session = await seed(
        db, kind="expert", root="/home/u/research/independent"
    )
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        other_task = (
            await led.handover(
                handover(other_session, key="independent"), owner_actor_id=OWNER
            )
        )["task_id"]
        async with repo.transaction():
            await repo.enqueue_command(
                session_id=other_session,
                sandbox_id=other_sandbox,
                kind="task.drive",
                payload={"task_id": other_task},
            )
        with pytest.raises(NotFound):
            await led.request_cancel(task_id, owner_actor_id=OTHER, control=body)
        with pytest.raises(StaleStateVersion):
            await led.request_cancel(
                task_id,
                owner_actor_id=OWNER,
                control=body.model_copy(update={"snapshot": "sha256:" + "a" * 64}),
            )
        original = repo.enqueue_command

        async def fault(**kw):
            assert kw["kind"] == "turn.interrupt"
            await original(**kw)
            raise RuntimeError("after queue insert")

        monkeypatch.setattr(repo, "enqueue_command", fault)
        with pytest.raises(RuntimeError, match="after queue insert"):
            await led.request_cancel(task_id, owner_actor_id=OWNER, control=body)
        task = await repo.get_task(task_id)
        assert task["state"] == "RUNNING" and not task["cancel_requested_at"]
        assert not await control.decisions(repo, task)
        assert not await s.scalar(
            text(
                "select count(*) from workbench_commands where kind='turn.interrupt' or dispatch_state='cancelled'"
            )
        )

    async def cancel():
        async with db() as s:
            return await Ledger(WorkbenchRepository(s)).request_cancel(
                task_id, owner_actor_id=OWNER, control=body
            )

    a, b = await asyncio.gather(cancel(), cancel())
    assert a == b and a["control_revision"] == 1
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        with pytest.raises(IdempotencyConflict):
            await led.request_cancel(
                task_id,
                owner_actor_id=OWNER,
                control=body.model_copy(update={"revision": 1}),
            )
        with pytest.raises(StaleStateVersion):
            await led.request_cancel(
                task_id,
                owner_actor_id=OWNER,
                control=body.model_copy(update={"operation_id": uuid4()}),
            )
        task = await repo.get_task(task_id)
        (decision,) = await control.decisions(repo, task)
        assert decision["closed_commands"] >= 1
        rows = (
            await s.execute(
                text("select payload,dispatch_state,kind from workbench_commands")
            )
        ).all()
        (stop,) = [r for r in rows if r.kind == "turn.interrupt"]
        assert stop.payload["operation_id"] == str(body.operation_id)
        assert stop.payload["turn_id"] == "original-turn"
        from app.bootstrap.workbench import build_runner
        from app.infrastructure.workbench.publisher import RedisPublisher

        runner = build_runner(
            db,
            publisher=RedisPublisher(None, "control"),
            runner_id="owner-stop",
            poll_seconds=0.05,
        )
        with pytest.raises(StaleStateVersion, match="No matching task cancellation"):
            await runner._verify_interrupt(
                repo, {"session_id": sid, "id": str(uuid4()), "payload": stop.payload}
            )

        assert [
            r.dispatch_state
            for r in rows
            if r.kind == "task.drive" and r.payload["task_id"] != task_id
        ] == ["ready"]
        assert all(
            r.dispatch_state == "cancelled"
            for r in rows
            if r.kind == "task.drive" and r.payload["task_id"] == task_id
        )

        async def receipt():
            return (
                await control.view(
                    repo,
                    await repo.get_task(task_id),
                    await repo.list_attempts(task_id),
                )
            )["cancellation"]

        assert await receipt() == {"turn": "queued", "fees_pending": True, "calls": []}
        async with repo.transaction():
            await s.execute(
                text(
                    "update workbench_commands set dispatch_state='check',status='failed' where kind='turn.interrupt'"
                )
            )
            for thread, turn in [
                ("other", "original-turn"),
                ("original-thread", "later"),
            ]:
                await repo.append_event(
                    session_id=sid,
                    kind="turn",
                    event_type="turn/completed",
                    payload={"threadId": thread, "turn": {"id": turn}},
                )
        assert (await receipt())["turn"] == "check"
        assert await cancel() == a
        assert (
            await s.scalar(
                text(
                    "select count(*) from workbench_commands where kind='turn.interrupt'"
                )
            )
            == 1
        )
        async with repo.transaction():
            await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/completed",
                payload={
                    "threadId": "original-thread",
                    "turn": {"id": "original-turn"},
                },
            )
        assert await receipt() == {"turn": "ended", "fees_pending": True, "calls": []}
        for _ in range(2):
            await led.turn_meter.record_late_cost(
                task_id,
                attempt_id=attempt,
                turn_id="original-turn",
                consumed=Decimal("0.25"),
                tokens={"total": 15},
            )
        assert Decimal((await repo.get_task(task_id))["budget"]["used"]) == Decimal(
            "0.25"
        )
        assert not (await receipt())["fees_pending"]


async def test_no_native_identity_does_not_interrupt_the_current_thread(db):
    task_id, _, _, _ = await running(db, bound=False)
    async with db() as s:
        repo = WorkbenchRepository(s)
        result = await Ledger(repo).request_cancel(
            task_id, control="runtime", owner_actor_id=OWNER
        )
        assert result["state"] == "CANCELLED"
        task = await repo.get_task(task_id)
        assert not await s.scalar(
            text("select count(*) from workbench_commands where kind='turn.interrupt'")
        )
        assert (await control.view(repo, task, await repo.list_attempts(task_id)))[
            "cancellation"
        ]["turn"] == "check"


@pytest.mark.parametrize("stage", ["queued", "asking", "approved"])
async def test_cancel_managed_call_before_dispatch(db, monkeypatch, stage):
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
        done = await client.put(
            path + "/execution",
            json={
                "revision": 1,
                "resources": [{"scope_id": s["resource_id"]} for s in preview["steps"]],
                "preview_digest": preview["preview_digest"],
            },
        )
        assert done.status_code == 200
        task = done.json()["task_id"]
        base = f"/api/workbench/tasks/{task}"

        async def read():
            result = await client.get(base + "/steps")
            assert result.status_code == 200, result.text[:80]
            return result.json()["control"]

        original = await read()
        assert original["revision"] == 0
        request = {
            "revision": original["revision"],
            "snapshot": original["snapshot"],
            "action": "cancel",
            "operation_id": str(uuid4()),
        }
        if stage == "queued":
            assert (
                await client.post(base + "/cancel", json=request)
            ).status_code == 404
            for invalid in (
                None,
                {},
                {"action": "cancel"},
                "runtime",
                {**request, "legacy": True},
            ):
                assert (
                    await client.post(base + "/control", json=invalid)
                ).status_code == 422
            assert await read() == original
        else:
            await drive(runner)
            async with db() as s:
                calls = await WorkbenchRepository(s).list_task_calls(actor, task)
                (first,) = [c for c in calls if c["kind"] == "tool"]
            assert first["status"] == "awaiting_approval"
            if stage == "approved":

                async def deferred(self, owner, call_id):
                    from app.domain.workbench.skill_execution import public_call

                    return public_call(await self.repo.capability_call(owner, call_id))

                with monkeypatch.context() as mp:
                    mp.setattr(ActionDelivery, "dispatch_approved", deferred)
                    accepted = await client.post(
                        f"/api/workbench/capability-calls/{first['id']}/decision",
                        json=approval(first).model_dump(mode="json"),
                    )
                    assert (
                        accepted.status_code == 200
                        and accepted.json()["status"] == "pending_dispatch"
                    )
        result = await client.post(base + "/control", json=request)
        assert result.status_code == 202, result.text[:120]
        assert (
            await client.post(base + "/control", json=request)
        ).json() == result.json()
        expired = {**request, "operation_id": str(uuid4()), "revision": 1}
        assert (await client.post(base + "/control", json=expired)).status_code == 409
        if stage == "asking":
            stale = await client.post(
                f"/api/workbench/capability-calls/{first['id']}/decision",
                json=approval(first).model_dump(mode="json"),
            )
            assert stale.status_code in (403, 409)
        await drive(runner)
        cancelled = await read()
        assert (
            cancelled["revision"] == 1 and cancelled["snapshot"] == original["snapshot"]
        )
        receipt = cancelled["cancellation"]
        assert receipt["turn"] == "none" and not receipt["fees_pending"]
        assert [c["status"] for c in receipt["calls"]] == {
            "queued": [],
            "asking": ["expired"],
            "approved": ["not_dispatched"],
        }[stage]
        async with db() as s:
            repo = WorkbenchRepository(s)
            assert not await repo.task_waits(task)
            assert (await repo.get_task(task))["state"] == "CANCELLED"
