"""Stop requests, meter receipts and business results have independent lifetimes."""

import asyncio
import os
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from program_control_fixture import command_for, empty_workshop
from sqlalchemy import text
from test_formal_execution_db import approve, status
from test_formal_script_execution_db import (
    RecordedExecutor,
    collect_script,
    script_setup,
)
from test_registry_source_tasks_db import confirm, script_evidence, setup
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db

from app.application.workbench import program_controls as controls
from app.application.workbench.source_tasks import drive_script
from app.domain.workbench.capabilities import ScriptNotProvisioned
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.script_contract_generated import ScriptNotStarted
from app.infrastructure.workbench.repository import WorkbenchRepository


@pytest.mark.parametrize("formal", [False, True], ids=["direct", "formal"])
@pytest.mark.parametrize("failure", ["unstarted", "lost_prepare", "prepared"])
async def test_stop_during_prepare(db, formal, failure):
    if formal:
        req, factory, conductor, executor = await script_setup(db)
        await conductor.advance(str(req.run_id))
        action = await status(db, req, factory)
    else:
        sid, req, factory, executor = await setup(db, "script")

    async def interrupt(owner, run, body):
        async with db() as other:
            await factory(WorkbenchRepository(other)).delivery.cancel_script(owner, run)
        if failure == "unstarted":
            raise ScriptNotProvisioned("slot_occupied_before_creation", "Slot occupied")
        if failure == "lost_prepare":
            raise TimeoutError()

    executor.prepare = interrupt
    executor.request_stop = AsyncMock()
    if formal:
        await approve(db, req, factory, action)
    else:
        async with db() as session:
            svc = factory(WorkbenchRepository(session))
            tid = await confirm(svc, sid, req)
            await drive_script(svc, tid)
    executor.request_stop.assert_awaited_once()
    assert executor.request_stop.await_args is not None
    owner, cid = executor.request_stop.await_args.args
    async with db() as session:
        repo = WorkbenchRepository(session)
        await factory(repo).delivery.reconcile_scripts()
        call = await repo.capability_call(owner, cid)
        assert call["detail"]["result"]["stop_requested"] is True
        entries = await repo.script_budget_entries(cid)
        if failure == "unstarted":
            assert call["status"] == "failed"
            assert entries["consume"]["amount"] == 0
            assert entries["release"]["amount"] == entries["reserve"]["amount"]
        else:
            assert call["status"] == "unknown"
            assert set(entries) == {"reserve"}
    assert not executor.calls
    executor.request_stop.assert_awaited_once()


@pytest.mark.parametrize("outcome", ["lost", "stopped", "unstarted", "wrong_meter"])
async def test_stop_receipts_are_scoped_to_the_attempt(db, outcome):
    sid, req, factory, executor = await setup(db, "script")
    executor.request_stop = AsyncMock(side_effect=TimeoutError())
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        tid = await confirm(svc, sid, req)
        await drive_script(svc, tid)
        [cid] = executor.calls
        executor.receipts[cid] = {"state": "absent" if outcome == "lost" else "running"}
        await svc.delivery.cancel_script(OWNER, cid)
        await svc.delivery.cancel_script(OWNER, cid)
        executor.request_stop.assert_awaited_once_with(OWNER, cid)
        pending = await script_evidence(repo, tid)
        assert pending.script_usage and pending.script_usage.stop_requested
        assert (
            pending.script_usage.container == "pending"
            and pending.script_usage.seconds is None
        )
        assert pending.ledger_amount is None
        if outcome == "lost":
            await svc.delivery.reconcile_scripts()
            unknown = await script_evidence(repo, tid)
            assert (
                unknown.operation_status == "unknown"
                and unknown.script_usage == pending.script_usage
            )
        executor.receipts[cid] = {"state": "failed", "error": "test exit"}
        if outcome == "unstarted":
            executor.meters[cid] = ScriptNotStarted(
                run_id=cid, job_uid=uuid4(), pod_uid=uuid4(), reason="unscheduled"
            )
        await svc.delivery.reconcile_scripts()
        await svc.delivery.reconcile_scripts()
        if outcome == "wrong_meter":
            async with repo.transaction():
                await session.execute(
                    text("""
                    UPDATE workbench_budget_ledger SET script_evidence=jsonb_set(
                        script_evidence,'{meter,run_id}',to_jsonb(CAST(:other AS text)))
                    WHERE script_call_id=:id AND entry IN ('consume','release')
                """),
                    dict(other=str(uuid4()), id=cid),
                )
        record = await script_evidence(repo, tid)
        assert record.operation_status == ("unknown" if outcome == "lost" else "failed")
        usage = record.script_usage
        assert usage and usage.stop_requested
        if outcome == "wrong_meter":
            assert (
                usage.container == "pending"
                and usage.seconds is None
                and record.ledger_amount is None
            )
        else:
            assert usage.container == (
                "not_started" if outcome == "unstarted" else "ended"
            )
            assert usage.seconds == ("0" if outcome == "unstarted" else "4")
            assert usage.seconds is not None and record.ledger_amount is not None
            assert Decimal(record.ledger_amount) == Decimal(usage.seconds) * Decimal(
                ".01"
            )
        assert executor.calls == [cid]
        assert not set(usage.model_dump()) - {"container", "seconds", "stop_requested"}
        assert all(
            k not in record.model_dump_json()
            for k in ("pod_uid", "job_uid", "container_id")
        )
        assert set(await repo.script_budget_entries(cid)) == {
            "reserve",
            "consume",
            "release",
        }


@pytest.mark.skipif(
    not os.environ.get("SCRIPT_TEST_PROVISIONER_URL"), reason="requires isolated worker"
)
async def test_real_container_control_during_direct_execution(db):
    sid, req, factory, executor = await setup(
        db, "script", "import time\ntime.sleep(25)", executor=RecordedExecutor()
    )

    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        tid = await confirm(svc, sid, req)
        await drive_script(svc, tid)
        [call] = await repo.list_task_calls(OWNER, tid)
        cid = call["id"]
        assert (await executor.status(OWNER, cid)).state == "running"
        await asyncio.sleep(1)
        pin = ProgramTarget(**{k: getattr(req, k) for k in ProgramTarget.model_fields})
        await controls.change(
            svc,
            OWNER,
            await command_for(repo, OWNER, pin, "disable"),
            workshop=empty_workshop,
        )
        await svc.delivery.reconcile_scripts()
        first = await script_evidence(repo, tid)
        assert first.script_usage and first.script_usage.stop_requested
    await collect_script(db, factory)
    async with db() as session:
        repo = WorkbenchRepository(session)
        record = await script_evidence(repo, tid)
        assert record.operation_status == "failed"
        assert record.script_usage and record.script_usage.stop_requested
        assert record.script_usage.container == "ended"
        assert (
            record.script_usage.seconds is not None and record.ledger_amount is not None
        )
        seconds = Decimal(record.script_usage.seconds)
        assert Decimal(0) < seconds < 25
        assert Decimal(record.ledger_amount) == (seconds * Decimal(".01")).quantize(
            Decimal(".000001"), rounding="ROUND_HALF_UP"
        )
        assert (await executor.status(OWNER, cid)).state == "absent"
        assert len(await repo.list_task_calls(OWNER, tid)) == 1
        assert [str(run) for run in executor.calls] == [str(cid)]
        print(
            f"disable while running: {seconds} container seconds, {record.ledger_amount} on the root budget"
        )


@pytest.mark.parametrize("boundary", ["build", "timeout", "internal", "input"])
async def test_formal_script_preparation_distinguishes_unstarted_from_uncertain(
    db, monkeypatch, caplog, boundary
):
    from app.application.workbench import formal_script_execution

    req, factory, conductor, executor = await script_setup(db)
    await conductor.advance(str(req.run_id))
    action = await status(db, req, factory)
    cid = action["actions"][0]["call_id"]
    executor.prepare = AsyncMock()
    executor.request_stop = AsyncMock()
    if boundary == "build":

        def invalid(*args, **kw):
            raise ValueError("fixture-private-input")

        monkeypatch.setattr(formal_script_execution, "method_script_input", invalid)
    elif boundary == "input":
        # Only a prepare reply can prove a Job was never created.
        executor.start = AsyncMock(
            side_effect=ScriptNotProvisioned(
                "slot_occupied_before_creation", "fixture-private-input"
            )
        )
    else:
        failure = TimeoutError if boundary == "timeout" else RuntimeError
        executor.prepare.side_effect = failure("fixture-private-input")

    await approve(db, req, factory, action)
    async with db() as session:
        repo = WorkbenchRepository(session)
        call = await repo.capability_call(OWNER, cid)
        rows = await repo.script_budget_entries(cid)
        if boundary == "build":
            executor.prepare.assert_not_awaited()
            executor.request_stop.assert_not_awaited()
            assert call["status"] == "failed"
            assert rows["consume"]["amount"] == 0
            assert rows["release"]["amount"] == rows["reserve"]["amount"]
        else:
            assert call["status"] == (
                "dispatching" if boundary == "input" else "unknown"
            )
            assert call["detail"]["result"]["stop_requested"] is True
            assert set(rows) == {"reserve"}
            executor.request_stop.assert_awaited_once_with(OWNER, cid)
            if boundary == "input":
                executor.start.assert_awaited_once()
            executor.prepare.assert_awaited_once()
    assert not executor.calls
    assert "fixture-private-input" not in str(call["detail"])
    assert "fixture-private-input" not in caplog.text


@pytest.mark.parametrize("started", [True, False])
async def test_meter_migration_keeps_the_original_funding_proof_and_never_guesses_a_revision(
    db, started
):
    import runpy
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from app.application.workbench.script_budget import verify_proof
    from app.domain.workbench.capabilities import digest
    from app.domain.workbench.execution_receipts import funding_proof

    def migrate(sync, direction):
        migration = runpy.run_path(
            str(
                Path(__file__).resolve().parents[1]
                / "alembic/versions/20261230_0170_billed_usage.py"
            )
        )

        with Operations.context(MigrationContext.configure(sync.connection())):
            migration[direction]()

    sid, req, factory, executor = await setup(db, "script")
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        tid = await confirm(svc, sid, req)
        await drive_script(svc, tid)
        [cid] = executor.calls
        async with repo.transaction():
            with pytest.raises(RuntimeError, match="Reconcile original"):
                await session.run_sync(migrate, "upgrade")
        executor.receipts[cid] = {"state": "failed", "error": "stopped"}
        if not started:
            executor.meters[cid] = ScriptNotStarted(
                run_id=cid, job_uid=uuid4(), pod_uid=uuid4(), reason="unscheduled"
            )
        await svc.delivery.reconcile_scripts()
        current = await repo.script_budget_entries(cid)
        async with repo.transaction():
            with pytest.raises(RuntimeError, match="Keep execution"):
                await session.run_sync(migrate, "downgrade")
            await session.execute(
                text("""
                UPDATE workbench_calls SET detail=detail #- '{script_quote,executor_digest}' WHERE id=:id
            """),
                dict(id=cid),
            )
            await session.execute(
                text("""
                UPDATE workbench_budget_ledger SET script_evidence=script_evidence-'executor_digest'
                WHERE script_call_id=:id AND entry='reserve'
            """),
                dict(id=cid),
            )
            await session.run_sync(migrate, "downgrade")
        before = await repo.script_budget_entries(cid)
        raw = before["consume"]["script_evidence"]
        assert (
            raw["meter"] == current["consume"]["script_evidence"]["meter"]["evidence"]
        )
        async with repo.transaction():
            await session.run_sync(migrate, "upgrade")
        after = await repo.script_budget_entries(cid)
        quote = after["reserve"]["script_evidence"]
        charged = after["consume"]
        assert "executor_digest" not in quote and before["reserve"] == after["reserve"]
        assert funding_proof(charged["script_evidence"]) == digest(raw)
        assert charged["script_evidence"] == after["release"]["script_evidence"]
        assert (
            verify_proof(
                dict(
                    quote=quote,
                    amount=charged["amount"],
                    usage=charged["script_evidence"],
                ),
                cid,
                quote,
                allow_unstarted=True,
            )
            == current["consume"]["amount"]
        )
        assert executor.calls == [cid]
