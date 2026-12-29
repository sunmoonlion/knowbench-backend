"""A verified pre-creation conflict waits on the original approval and call."""

import asyncio
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_formal_method_use_routes_db import application
from test_formal_script_execution_db import Executor
from test_program_trials_db import PATH, review
from test_registry_source_tasks_db import confirm, setup
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db

from app.application.workbench.source_tasks import drive_script
from app.domain.workbench.capabilities import ScriptNotProvisioned
from app.infrastructure.workbench.repository import WorkbenchRepository


class Slots(Executor):
    def __init__(self):
        super().__init__()
        self.preparations = []
        self.occupied = True

    async def prepare(self, owner, run, body):
        self.preparations.append(run)
        if self.occupied:
            raise ScriptNotProvisioned("slot_occupied_before_creation", "No capacity")


async def due(db, cid):
    async with db.begin() as s:
        await s.execute(
            text("""
            UPDATE workbench_calls SET updated_at=now()-interval '1 minute',
               receipt_retry_at=now()-interval '1 second'
            WHERE id=:cid AND status='pending_dispatch'
        """),
            {"cid": cid},
        )


async def reduce_ceiling(db, task):
    async with db.begin() as s:
        assert await s.scalar(
            text("""UPDATE workbench_budget_members SET ceiling=0
                    WHERE task_id=(SELECT root_id FROM workbench_budget_members
                                   WHERE task_id=:tid) AND ceiling>0
                    RETURNING task_id"""),
            {"tid": task},
        )


@pytest.mark.parametrize(
    "action", ["available", "stop", "withdraw", "budget", "after_launch"]
)
async def test_queued_trial_rechecks_one_approval_before_start(db, action):
    from program_control_fixture import withdraw

    executor = Slots()
    _, req, factory, _ = await setup(db, "script", executor=executor)
    pin = req.model_dump(mode="json", include={"source_id", "version", "digest"})
    key = dict(pin, trial_id=str(req.trial_id))
    async with AsyncClient(
        transport=ASGITransport(application(db, factory)), base_url="http://testserver"
    ) as web:
        body = await review(
            web, dict(req.model_dump(mode="json"), expected={"receipt": "office"})
        )
        submitted = (await web.post(PATH, json=body)).json()
        assert submitted["waiting_for_capacity"] is False
        task = submitted["task_id"]
        async with db() as s:
            repo = WorkbenchRepository(s)
            svc = factory(repo)
            await drive_script(svc, task)
            [call] = await repo.list_task_calls(OWNER, task)
            cid = call["id"]
            assert call["status"] == "pending_dispatch"
            assert set(await repo.script_budget_entries(cid)) == {"reserve"}
            assert not await repo.pending_metered_scripts()
            assert not await repo.pending_dispatches()
            await svc.delivery.dispatch_approved(OWNER, cid)
        assert executor.preparations == [cid] and not executor.calls
        queued = (await web.get(PATH, params=key)).json()
        assert queued["state"] == "queued" and queued["waiting_for_capacity"]
        assert queued["can_stop"] and queued["attempt_id"]
        assert queued["actual"] is queued["seconds"] is queued["amount"] is None
        assert queued["comparison"] == "pending"
        if action == "stop":
            for _ in range(2):
                reply = await web.post(
                    PATH + "/" + key["trial_id"] + "/stop",
                    params=pin,
                    json={"attempt_id": queued["attempt_id"]},
                )
                assert reply.json()["state"] == "stopped"
        if action == "withdraw":
            async with db() as s:
                repo = WorkbenchRepository(s)
                async with repo.transaction():
                    await withdraw(repo, OWNER, req.source_id, 1, req.digest)
        if action == "budget":
            await reduce_ceiling(db, task)
        executor.occupied = False
        await due(db, cid)

        async def resume():
            async with db() as s:
                await factory(WorkbenchRepository(s)).delivery.recover_approved()

        await asyncio.gather(resume(), resume())
        if action == "after_launch":
            await reduce_ceiling(db, task)
        async with db() as s:
            svc = factory(WorkbenchRepository(s))
            await svc.delivery.reconcile_scripts()
            await drive_script(svc, task)
            [final] = await svc.repo.list_task_calls(OWNER, task)
            assert final["id"] == cid and final["attempt_id"] == call["attempt_id"]
            budget = await svc.repo.script_budget_entries(cid)
            assert set(budget) == {"reserve", "release", "consume"}
            assert (
                budget["release"]["amount"] + budget["consume"]["amount"]
                == budget["reserve"]["amount"]
            )
        after = (await web.get(PATH, params=key)).json()
        assert after["waiting_for_capacity"] is False
        assert (
            after["state"]
            == {
                "stop": "stopped",
                "withdraw": "failed",
                "budget": "failed",
                "available": "succeeded",
                "after_launch": "succeeded",
            }[action]
        )
        if action in ("available", "after_launch"):
            assert executor.calls == [cid] and executor.preparations == [cid, cid]
            assert (
                after["actual"] == {"receipt": "office"}
                and after["comparison"] == "matched"
            )
        else:
            assert not executor.calls and executor.preparations == [cid]
            assert budget["consume"]["amount"] == 0


async def test_conflict_after_prepare_never_requeues_a_possible_delivery(db):
    class UncertainStart(Slots):
        async def start(self, owner, run, body):
            self.calls.append(run)
            raise ScriptNotProvisioned("slot_occupied_before_creation", "Late reply")

    executor = UncertainStart()
    executor.occupied = False
    sid, req, factory, _ = await setup(db, "script", executor=executor)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = factory(repo)
        tid = await confirm(svc, sid, req)
        await drive_script(svc, tid)
        [call] = await repo.list_task_calls(OWNER, tid)
        cid = call["id"]
        assert call["status"] == "dispatching"
        assert call["detail"]["result"]["stop_requested"]
        assert not await repo.pending_dispatches()
        assert set(await repo.script_budget_entries(cid)) == {"reserve"}
        assert executor.preparations == executor.calls == [cid]


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("decision", ["available", "stop", "budget", "after_launch"])
async def test_formal_slot_wait_keeps_approval_and_settles_once(
    db, registered, decision
):
    from test_formal_execution_db import approve, settle, status
    from test_formal_script_execution_db import script_setup

    executor = Slots()
    req, factory, conductor, _ = await script_setup(db, executor, registered=registered)
    await conductor.advance(str(req.run_id))
    action = await status(db, req, factory)
    cid = action["actions"][0]["call_id"]
    await approve(db, req, factory, action)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = factory(repo)
        call = await repo.capability_call(OWNER, cid)
        assert call["status"] == "pending_dispatch"
        assert call["receipt_problem"] == "slot_occupied_before_creation"
        assert set(await repo.script_budget_entries(cid)) == {"reserve"}
        if decision == "stop":
            for _ in range(2):
                assert (await svc.delivery.cancel_script(OWNER, cid))[
                    "status"
                ] == "not_dispatched"
    if decision == "budget":
        await reduce_ceiling(db, call["task_id"])
    blocked = decision in ("stop", "budget")
    executor.occupied = False
    await due(db, cid)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = factory(repo)
        await svc.delivery.recover_approved()
        if decision == "after_launch":
            await reduce_ceiling(db, call["task_id"])
        await svc.delivery.reconcile_scripts()
        assert executor.calls == ([] if blocked else [cid])
        assert executor.preparations == ([cid] if blocked else [cid, cid])
        row = await repo.capability_call(OWNER, cid)
        assert row["attempt_id"] == call["attempt_id"]
        assert not row["receipt_problem"]
        entries = await repo.script_budget_entries(cid)
        assert set(entries) == {"reserve", "consume", "release"}
        assert entries["consume"]["amount"] == (0 if blocked else Decimal("0.04"))
    await settle(conductor, req)
    result = await status(db, req, factory)
    assert result["status"] == ("failed" if blocked else "passed")
