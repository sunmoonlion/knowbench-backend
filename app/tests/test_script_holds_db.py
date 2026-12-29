"""Exercise the real approval, durable funding gate and original script receipt."""

import os
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
import test_formal_script_execution_db as scripts
from sqlalchemy import text
from test_workbench_ledger_db import db as db

from app.application.workbench.script_holds import reconcile
from app.application.workbench.usage_reporting import deliver
from app.domain.billing_usage import UsageAck
from app.domain.script_holds import HoldReceipt
from app.domain.workbench.errors import TestCleanupPending as CleanupPending
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.script_holds import HoldQueue
from app.infrastructure.workbench.usage_outbox import UsageQueue

pytestmark = pytest.mark.asyncio


class Receiver:
    def __init__(self):
        self.calls = []
        self.hold = uuid4()
        self.amount = None

    async def send(self, command, *, lookup=None):
        if lookup is not None:
            self.amount = command.meter.estimate
            return UsageAck(
                reference=command.reference,
                evidence=command.evidence,
                recorded=datetime.now(UTC),
                nature="runtime_estimate"
                if command.meter.kind == "script"
                else "provider_estimate",
                amount=self.amount,
            )
        r = command.request
        self.calls.append(command.action)
        if len(self.calls) == 1:
            raise TimeoutError("Hold acknowledged after the connection closed")
        return HoldReceipt(
            simulated=True,
            reference=r.reference,
            authorization=r.authorization,
            state="held" if command.action == "lookup" else "spent",
            issue=None,
            amount=None if command.action == "lookup" else self.amount,
            reservation=self.hold,
        )


async def enable_trial_author(db):
    async with db.begin() as s:
        await s.execute(
            text("""
            UPDATE auth_user SET surface='web',organization='test',active=true
            WHERE id=:owner AND subject='author'
            """),
            dict(owner=scripts.OWNER),
        )


async def test_trial_waits_for_both_usage_and_original_settlement(db):
    from test_registry_source_tasks_db import confirm, setup

    from app.application.workbench import program_trials, resource_history
    from app.application.workbench.source_tasks import drive_script
    from app.domain.workbench.resource_history import UsageFilters

    owner = scripts.OWNER
    sid, req, factory, executor = await setup(
        db, "script", tariff=scripts.TARIFF.model_copy(update={"payment": "simulation"})
    )
    async with db.begin() as session:
        await session.execute(
            text("""INSERT INTO auth_user(id,issuer,subject,surface,organization,active)
                    VALUES (:owner,'test','author','web','test',true)"""),
            dict(owner=owner),
        )
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        tid = await confirm(svc, sid, req)
        await drive_script(svc, tid)
        [call] = await repo.list_task_calls(owner, tid)
    client = Receiver()
    assert await reconcile(HoldQueue(db), client)
    async with db.begin() as session:
        await session.execute(
            text("UPDATE workbench_script_funding SET next_check=now()")
        )
    assert await reconcile(HoldQueue(db), client)
    async with db() as session:
        svc = factory(WorkbenchRepository(session))
        await svc.delivery.dispatch_approved(owner, str(call["id"]))
        await svc.delivery.reconcile_scripts()
        await drive_script(svc, tid)

    async def check(session, confirmed):
        repo = WorkbenchRepository(session)
        page = await resource_history.history(
            repo, owner, UsageFilters.model_validate({"task_id": tid})
        )
        [item] = page.items
        assert item.fee == ("confirmed" if confirmed else "unconfirmed")
        trial = await program_trials.history(repo, owner, req, trial_id=req.trial_id)
        assert trial and trial.state == "succeeded" and trial.amount == "0.040000"
        assert trial.fee_confirmed is confirmed

    async with db() as session:
        await check(session, False)

    class Usage:
        lookups = []

        async def send(self, record, *, lookup):
            self.lookups.append(lookup)
            receipt = await client.send(record, lookup=lookup)
            if not lookup:
                return receipt.model_copy(update={"amount": "0.05"})
            return receipt

    usage = Usage()
    assert await deliver(UsageQueue(db), usage)
    assert not await reconcile(HoldQueue(db), client)
    async with db.begin() as session:
        assert (
            await session.scalar(text("SELECT issue FROM workbench_usage_outbox"))
            == "check_original"
        )
        await session.execute(
            text("UPDATE workbench_usage_outbox SET next_check=now()")
        )
    assert await deliver(UsageQueue(db), usage)
    assert usage.lookups == [False, True]
    async with db() as session:
        await check(session, False)

    # An already stored receipt can still be inconsistent with the original debit.
    async with db.begin() as session:
        await session.execute(
            text(
                """UPDATE workbench_usage_outbox SET ack=jsonb_set(ack,'{amount}','"0.05"')"""
            )
        )
    assert await reconcile(HoldQueue(db), client)
    assert client.calls == ["reserve", "lookup"]
    async with db.begin() as session:
        await check(session, False)
        await session.execute(
            text(
                """UPDATE workbench_usage_outbox SET ack=jsonb_set(ack,'{amount}',fact->'estimate')"""
            )
        )
        await session.execute(
            text("UPDATE workbench_script_funding SET next_check=now()")
        )
    assert await reconcile(HoldQueue(db), client)
    async with db() as session:
        await check(session, True)
        await session.execute(text("UPDATE workbench_script_funding SET amount=0"))
        await check(session, False)
    assert (
        client.calls == ["reserve", "lookup", "lookup", "settle"]
        and len(executor.calls) == 1
    )


async def test_before_dispatch_and_restart(db, monkeypatch):
    monkeypatch.setattr(
        scripts, "TARIFF", scripts.TARIFF.model_copy(update={"payment": "simulation"})
    )
    req, factory, conductor, executor = await scripts.script_setup(db)
    await conductor.advance(str(req.run_id))
    pending = await scripts.status(db, req, factory)
    cid = pending["actions"][0]["call_id"]
    await enable_trial_author(db)
    await scripts.approve(db, req, factory, pending)
    await verify_lost_hold(db, factory, executor, cid)


@pytest.mark.skipif(
    not os.environ.get("SCRIPT_TEST_PROVISIONER_URL"),
    reason="requires an isolated script provisioner",
)
async def test_program_reconciles_original_hold_before_real_delivery(db):
    from test_registry_source_tasks_db import confirm, worker_sample

    from app.application.workbench.source_tasks import drive_script

    sid, req, factory, executor, expected = await worker_sample(
        db,
        "function",
        executor=scripts.RecordedExecutor(),
        tariff=scripts.TARIFF.model_copy(update={"payment": "simulation"}),
    )
    async with db() as session, session.begin():
        await session.execute(
            text("""
            INSERT INTO auth_user(id,issuer,subject,surface,organization,active)
            VALUES (:owner,'test','author','web','test',true)
        """),
            dict(owner=scripts.OWNER),
        )
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        tid = await confirm(svc, sid, req)
        await drive_script(svc, tid)
        task = await repo.get_task(tid)
        attempt = await repo.get_attempt(str(task["active_attempt_id"]))
        cid = str(attempt["refs"]["capability_call_id"])
        assert set(await repo.script_budget_entries(cid)) == {"reserve"}

    await verify_lost_hold(db, factory, executor, cid)
    async with db() as session:
        repo = WorkbenchRepository(session)
        await drive_script(factory(repo), tid)
        assert (await repo.get_task(tid))["state"] == "SUCCEEDED"
        artifact = await repo.get_artifact(
            task_id=tid, name="registry-result", version=1
        )
        assert artifact is not None and artifact["content"] == expected
        assert (await executor.status(scripts.OWNER, cid)).state == "absent"


async def execute_after_lost_hold(db, factory, executor, cid):
    assert not executor.calls
    client = Receiver()
    assert await reconcile(HoldQueue(db), client)
    async with db() as s:
        repo = WorkbenchRepository(s)
        await factory(repo).delivery.dispatch_approved(scripts.OWNER, cid)
        assert not executor.calls
        waiting = await repo.capability_call(scripts.OWNER, cid)
        task_id = str(waiting["task_id"])
        assert waiting["status"] == "pending_dispatch"
        before = await repo.commission_budget(task_id)
        assert before.blocked and before.local_pending
        await s.execute(text("UPDATE workbench_script_funding SET next_check=now()"))
        await s.commit()
    assert await reconcile(HoldQueue(db), client)
    assert client.calls == ["reserve", "lookup"]
    async with db() as s:
        after = await WorkbenchRepository(s).commission_budget(task_id)
        assert not after.blocked and after.local_pending
        assert after.held == before.held > 0
    for _ in range(2):
        async with db() as s:
            await factory(WorkbenchRepository(s)).delivery.dispatch_approved(
                scripts.OWNER, cid
            )
    assert [str(run) for run in executor.calls] == [str(cid)]
    await scripts.collect_script(db, factory)
    return client


async def verify_lost_hold(db, factory, executor, cid):
    client = await execute_after_lost_hold(db, factory, executor, cid)
    assert not await reconcile(HoldQueue(db), client)
    assert await deliver(UsageQueue(db), client)
    assert await reconcile(HoldQueue(db), client)
    assert client.calls == ["reserve", "lookup", "settle"]
    async with db() as s:
        row = (await s.execute(text("SELECT * FROM workbench_script_funding"))).one()
        assert row.state == "spent" and row.next_check is None
        assert row.reservation == client.hold
        assert str(row.amount) == client.amount
        assert str(row.reference) == str(cid)
        charge = (await WorkbenchRepository(s).script_budget_entries(cid))["consume"]
        scripts.check_script_charge(charge)
        assert Decimal(row.amount) == charge["amount"]
    assert not await deliver(UsageQueue(db), client)
    assert not await reconcile(HoldQueue(db), client)


async def test_expiry_waits_for_verified_program_settlement(db, monkeypatch):
    monkeypatch.setattr(
        scripts, "TARIFF", scripts.TARIFF.model_copy(update={"payment": "simulation"})
    )
    req, factory, conductor, executor = await scripts.script_setup(db, registered=True)
    run_id = str(req.run_id)
    await conductor.advance(run_id)
    waiting = await scripts.status(db, req, factory)
    cid = waiting["actions"][0]["call_id"]
    await enable_trial_author(db)
    await scripts.approve(db, req, factory, waiting)
    client = await execute_after_lost_hold(db, factory, executor, cid)
    await scripts.settle(conductor, req)
    original = await scripts.status(db, req, factory)
    assert original["status"] == "passed"
    assert original["program_charges"]["pending"]

    async def assert_held():
        with pytest.raises(CleanupPending):
            async with db.begin() as session:
                await WorkbenchRepository(session).purge_test_run(run_id)
        assert await scripts.status(db, req, factory) == original

    await assert_held()
    assert await deliver(UsageQueue(db), client)
    await assert_held()
    assert await reconcile(HoldQueue(db), client)
    charged = await scripts.status(db, req, factory)
    assert charged == {
        **original,
        "program_charges": {**original["program_charges"], "pending": False},
    }
    for fault in (
        "DELETE FROM workbench_script_funding",
        "UPDATE workbench_script_funding SET amount=amount+0.01",
        "UPDATE workbench_usage_outbox SET ack=ack-'evidence'",
        """UPDATE workbench_attempts SET refs=refs ||
            '{"usage_pending":{"reserved":"0"}}'::jsonb""",
    ):
        async with db() as session:
            repo = WorkbenchRepository(session)
            async with repo.transaction():
                rollback = await session.begin_nested()
                await session.execute(text(fault))
                report = await scripts.FormalExecutions(repo, factory(repo)).status(
                    req.owner_subject, run_id, caller="knowlab"
                )
                assert report == original
                with pytest.raises(CleanupPending):
                    await repo.purge_test_run(run_id)
                await rollback.rollback()
    async with db.begin() as session:
        repo = WorkbenchRepository(session)
        await repo.purge_test_run(run_id)
        assert not await repo.script_budget_entries(cid)
    assert await scripts.status(db, req, factory) == charged
    assert client.calls == ["reserve", "lookup", "settle"] and len(executor.calls) == 1


async def test_original_quote_can_be_read_and_rated_but_cannot_make_another_hold(db):
    from datetime import timedelta

    from app.application.workbench.script_budget import reserve
    from app.domain.workbench.errors import IdempotencyConflict
    from app.domain.workbench.skill_execution import public_call

    req, factory, conductor, executor = await scripts.script_setup(db)
    await conductor.advance(str(req.run_id))
    pending = await scripts.status(db, req, factory)
    cid = pending["actions"][0]["call_id"]
    async with db() as s, s.begin():
        await s.execute(
            text("""
            UPDATE workbench_calls SET
             detail=detail #- '{script_quote,payment}' WHERE id=:id
        """),
            dict(id=cid),
        )
    async with db() as s:
        repo = WorkbenchRepository(s)
        call = await repo.capability_call(scripts.OWNER, cid)
        view = public_call(call)
        assert view["detail"]["script_quote"]["payment"] == "recorded"
        assert "accept" not in view["business_decision"]["options"]
        original = call["detail"]["script_quote"]
        assert "payment" not in original
        begin = datetime.now(UTC)
        meter = scripts.ScriptContainerMeter(
            run_id=cid,
            job_uid=uuid4(),
            pod_uid=uuid4(),
            container_id="test/recorded",
            started_at=begin,
            finished_at=begin + timedelta(seconds=2),
        )
        assert scripts.rated_usage(
            original, cid, scripts.usage_receipt(scripts.TARIFF.target, cid, meter)
        )[0] == Decimal("0.020000")
    async with db() as s, s.begin():
        await s.execute(
            text("""
            UPDATE workbench_calls SET status='pending_dispatch' WHERE id=:id
        """),
            dict(id=cid),
        )
    async with db() as s:
        repo = WorkbenchRepository(s)
        with pytest.raises(IdempotencyConflict):
            await reserve(repo, scripts.OWNER, cid, original)
        assert not await repo.script_budget_entries(cid)
        assert not await s.scalar(text("SELECT count(*) FROM workbench_script_funding"))
    assert not executor.calls
