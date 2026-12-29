"""A deleted program leaves an identity, its terms and the original receipts."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from formal_plan_support import freeze
from program_control_fixture import command_for, empty_workshop
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from test_formal_execution_db import approve, settle, status
from test_formal_script_execution_db import script_setup
from test_issue_programs_db import case
from test_program_controls_db import target
from test_program_environment_requests_db import draft
from test_registry_source_tasks_db import confirm, script_evidence, setup
from test_workbench_ledger_db import OTHER, OWNER
from test_workbench_ledger_db import db as db

from app.application.workbench import program_controls as controls
from app.application.workbench import program_trials, resource_history
from app.application.workbench.program_environment_requests import submit
from app.application.workbench.source_tasks import drive_script, preview
from app.application.workbench.usage_reporting import deliver
from app.bootstrap.workbench import workbench_stores
from app.domain.billing_usage import UsageAck
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.registry_sources import ProgramEnvironmentRequestCommand
from app.domain.workbench.resource_history import UsageFilters
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.usage_outbox import UsageQueue


@pytest.mark.parametrize("prior", [None, "disable", "withdraw"])
async def test_delete_only_the_confirmed_revision_and_recover_its_receipt(db, prior):
    key = uuid4()
    form = draft("3.13")
    pin = ProgramTarget(source_id=key, version=1, digest=form.content_digest())
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = SimpleNamespace(repo=repo)
        async with repo.transaction():
            for owner, n in ((OWNER, 1), (OWNER, 2), (OTHER, 1)):
                await repo.register_direct_revision(owner, key, n, form)
        old = None
        if prior:
            old = await controls.change(
                svc,
                OWNER,
                await command_for(repo, OWNER, pin, prior),
                workshop=empty_workshop,
            )
        cmd = await command_for(repo, OWNER, pin, "delete")

    async def remove():
        async with db() as session:
            return await controls.change(
                SimpleNamespace(repo=WorkbenchRepository(session)),
                OWNER,
                cmd,
                workshop=empty_workshop,
            )

    a, b = await asyncio.gather(remove(), remove())
    assert a == b and a.state == "deleting"
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = SimpleNamespace(repo=repo)
        assert (
            await session.scalar(
                text(
                    "select count(*) from workbench_registry_sources where content is not null"
                )
            )
            == 3
        )
        for manage in [True, False]:
            with pytest.raises(NotFound):
                await repo.direct_revision(OWNER, key, 1, pin.digest, management=manage)
        with pytest.raises(NotFound):
            await controls.receipt(repo, OTHER, cmd.operation_id)
        with pytest.raises(StaleStateVersion):
            await controls.change(
                svc,
                OWNER,
                cmd.model_copy(update={"operation_id": uuid4()}),
                workshop=empty_workshop,
            )
        with pytest.raises(IdempotencyConflict):
            await controls.change(
                svc,
                OWNER,
                cmd.model_copy(update={"version": 2}),
                workshop=empty_workshop,
            )
        assert [i["version"] for i in await repo.direct_registrations(OWNER)] == [2]
        with pytest.raises(StaleStateVersion):
            async with repo.transaction():
                await repo.register_direct_revision(OWNER, key, 1, form)
    stores = workbench_stores(db)
    await asyncio.gather(
        controls.clean_programs(stores), controls.clean_programs(stores)
    )
    result = await remove()
    assert (
        result.state == "deleted"
        and result.operation_id == a.operation_id
        and result.changed_at == a.changed_at
    )
    async with db() as session:
        repo = WorkbenchRepository(session)
        assert (
            await controls.receipt(repo, OWNER, cmd.operation_id, seen=True) == result
        )
        assert (
            await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        ).allowed == []
        if old:
            assert await controls.receipt(repo, OWNER, old.operation_id) == old
        newest, first = await repo.program_versions(OWNER, key, 2)
        assert (
            first["state"] == "deleted"
            and not first["unread"]
            and first["digest"] == pin.digest
        )
        assert (
            first["program_contract"] == newest["program_contract"]
            and newest["state"] == "active"
        )
        assert (
            await session.scalar(
                text(
                    "select count(*) from workbench_registry_sources where content is not null"
                )
            )
            == 2
        )
        assert (
            await session.scalar(
                text(
                    "select count(*) from workbench_program_changes where action='delete'"
                )
            )
            == 1
        )
        assert (await repo.direct_revision(OWNER, key, 2, pin.digest))[
            "content"
        ] == form.content
        assert (await repo.direct_revision(OTHER, key, 1, pin.digest))[
            "content"
        ] == form.content
    with pytest.raises(IntegrityError):
        async with db.begin() as session:
            await session.execute(
                text(
                    "update workbench_registry_sources set content='restore', erased_at=null,deletion_id=null where erased_at is not null"
                )
            )


async def test_cleanup_rolls_back_without_losing_the_operation(db, monkeypatch):
    _, req, service, _ = await setup(db, "script")
    pin = target(req)
    async with db() as session:
        repo = WorkbenchRepository(session)
        cmd = await command_for(repo, OWNER, pin, "delete")
        saved = await controls.change(
            service(repo), OWNER, cmd, workshop=empty_workshop
        )
    stores = workbench_stores(db)
    erase = WorkbenchRepository.erase_program

    async def interrupted(*args):
        await erase(*args)
        raise RuntimeError("worker interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchRepository, "erase_program", interrupted)
        await controls.clean_programs(stores)
    async with db() as session:
        repo = WorkbenchRepository(session)
        assert await controls.receipt(repo, OWNER, cmd.operation_id) == saved
        async with repo.transaction():
            assert await session.scalar(
                text(
                    "select content is not null from workbench_registry_sources where deletion_id=:op"
                ),
                {"op": cmd.operation_id},
            )
            await session.execute(
                text(
                    "update workbench_registry_sources set cleanup_after=now() where deletion_id=:op"
                ),
                {"op": cmd.operation_id},
            )
    await controls.clean_programs(stores)
    async with db() as session:
        repo = WorkbenchRepository(session)
        assert (
            await controls.receipt(repo, OWNER, cmd.operation_id)
        ).state == "deleted"


async def test_new_work_blocks_delete_until_settled_and_keeps_the_old_result(db):
    sid, req, service, executor = await setup(db, "script")
    pin = target(req)

    async def check_cost(store, *, confirmed, lookup=False):
        page = await resource_history.history(
            store, OWNER, UsageFilters.model_validate({"task_id": tid})
        )
        [item] = page.items
        detail = await resource_history.detail(store, OWNER, item.record_id)
        assert item.status == detail.status == "succeeded"
        assert item.fee == detail.fee == ("confirmed" if confirmed else "unconfirmed")
        assert item.amount == detail.amount == ("0.040000" if confirmed else None)
        assert len(detail.cost_receipts) == 1
        assert detail.billing_pending is not confirmed
        assert detail.pending_script_currency == ("CNY" if lookup else None)
        assert [r.reference for r in detail.billing_receipts] == (
            [item.record_id] if confirmed else []
        )
        trial = await program_trials.history(store, OWNER, req, trial_id=req.trial_id)
        assert (
            trial
            and trial.state == "succeeded"
            and trial.actual == {"receipt": "office"}
        )
        assert trial.amount == "0.040000" and trial.fee_confirmed is confirmed

    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        stale = await command_for(repo, OWNER, pin, "delete")
        tid = await confirm(svc, sid, req)
        view = await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        assert view.deletion_blocks == ["tasks"] and "delete" not in view.allowed
        with pytest.raises(StaleStateVersion):
            await controls.change(svc, OWNER, stale, workshop=empty_workshop)
        await drive_script(svc, tid)
        view = await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        assert {"calls", "unsettled"}.issubset(view.deletion_blocks)
        await svc.delivery.reconcile_scripts()
        await drive_script(svc, tid)
        assert (
            await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        ).deletion_blocks == ["unsettled"]
        await check_cost(repo, confirmed=False, lookup=True)
        for change, lookup in (
            ("issue='check_original'", True),
            ("issue='invalid_evidence'", False),
            ("fact=jsonb_set(fact,'{task}','\"another\"')", False),
            ("fact=jsonb_set(fact,'{estimate}','\"99\"')", False),
        ):
            async with db() as altered:
                await altered.execute(
                    text("UPDATE workbench_usage_outbox SET " + change)
                )
                await check_cost(
                    WorkbenchRepository(altered), confirmed=False, lookup=lookup
                )
        async with db.begin() as account:
            await account.execute(
                text("""
                INSERT INTO auth_user(id,issuer,subject,roles,scopes,surface)
                VALUES (:owner,'https://issuer.test','owner','[]','[]','web')
            """),
                dict(owner=OWNER),
            )

        async def acknowledge(record, *, lookup):
            assert not lookup
            return UsageAck(
                reference=record.reference,
                recorded=datetime.now(UTC),
                evidence=record.evidence,
                nature="runtime_estimate",
                amount=record.meter.estimate,
            )

        assert await deliver(UsageQueue(db), SimpleNamespace(send=acknowledge))
        await check_cost(repo, confirmed=True)
        original = await script_evidence(repo, tid)
        assert original.operation_status == "succeeded"
        for fault in (
            "ack=jsonb_set(ack,'{amount}','\"99\"')",
            "fact=jsonb_set(fact,'{attempt}','\"another\"')",
            "fact=jsonb_set(fact,'{seconds}','\"9\"')",
            "fact=jsonb_set(fact,'{session}','\"another\"')",
        ):
            async with db() as altered:
                await altered.execute(
                    text("UPDATE workbench_usage_outbox SET " + fault)
                )
                view, _ = await controls.review_version(
                    WorkbenchRepository(altered), OWNER, pin
                )
                await check_cost(WorkbenchRepository(altered), confirmed=False)
                assert (
                    view.deletion_blocks == ["unverified"]
                    and "delete" not in view.allowed
                )
                await altered.rollback()
        assert not (
            await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        ).deletion_blocks
        await controls.change(
            svc,
            OWNER,
            await command_for(repo, OWNER, pin, "delete"),
            workshop=empty_workshop,
        )
        with pytest.raises(NotFound):
            await preview(svc, OWNER, req)
    await controls.clean_programs(workbench_stores(db))
    async with db() as session:
        repo = WorkbenchRepository(session)
        assert (
            await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        ).state == "deleted"
        await check_cost(repo, confirmed=True)
        assert await script_evidence(repo, tid) == original
    assert len(executor.calls) == 1


async def test_open_issue_keeps_its_exact_version(db, monkeypatch):
    _, _, pin, executor, _, _ = await case(db, monkeypatch)
    async with db() as session:
        repo = WorkbenchRepository(session)
        view = await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        assert "retention" in view.deletion_blocks and "delete" not in view.allowed
        with pytest.raises(StaleStateVersion):
            await controls.change(
                SimpleNamespace(repo=repo),
                OWNER,
                await command_for(repo, OWNER, pin, "delete"),
                workshop=empty_workshop,
            )
        _, first = await repo.program_versions(OWNER, pin.source_id, 2)
        earlier = ProgramTarget.model_validate(
            {k: first[k] for k in ProgramTarget.model_fields}
        )
        assert (
            "delete"
            in (
                await controls.preview(repo, OWNER, earlier, workshop=empty_workshop)
            ).allowed
        )
    assert len(executor.calls) == 1


async def test_accepted_trial_already_blocks_removal_before_its_first_call(db):
    req, _, _, executor = await script_setup(db, registered=True)
    source = req.draft.source
    assert source
    pin = ProgramTarget(
        source_id=UUID(source.source), version=int(source.version), digest=source.digest
    )
    async with db() as session:
        view = await controls.preview(
            WorkbenchRepository(session), OWNER, pin, workshop=empty_workshop
        )
        assert "trials" in view.deletion_blocks and "delete" not in view.allowed
        assert not executor.calls


async def test_frozen_formal_method_retains_its_registered_program(db):
    req, factory, conductor, executor = await script_setup(db, registered=True)
    source = req.draft.source
    assert source
    pin = ProgramTarget(
        source_id=UUID(source.source), version=int(source.version), digest=source.digest
    )
    await conductor.advance(str(req.run_id))
    await approve(db, req, factory, await status(db, req, factory))
    async with db() as session:
        await factory(WorkbenchRepository(session)).delivery.reconcile_scripts()
    await settle(conductor, req)
    result = await status(db, req, factory)
    assert result["status"] == "passed"
    async with db() as session:
        repo = WorkbenchRepository(session)
        await factory(repo).formal_sources.register(
            freeze(req, result), caller="knowlab"
        )
        view = await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        assert "trials" not in view.deletion_blocks and "frozen" in view.deletion_blocks
        assert view.impact.frozen == 1 and "delete" not in view.allowed
        assert len(executor.calls) == 1


async def test_pending_environment_request_invalidates_delete_preview(db):
    form = draft()
    pin = ProgramTarget(source_id=uuid4(), version=1, digest=form.content_digest())
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = SimpleNamespace(repo=repo)
        async with repo.transaction():
            await repo.register_direct_revision(OWNER, pin.source_id, 1, form)
        stale = await command_for(repo, OWNER, pin, "delete")
        await submit(
            svc,
            OWNER,
            ProgramEnvironmentRequestCommand(operation_id=uuid4(), **pin.model_dump()),
        )
        with pytest.raises(StaleStateVersion):
            await controls.change(svc, OWNER, stale, workshop=empty_workshop)
        assert (
            await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        ).deletion_blocks == ["requests"]
        cmd = await command_for(repo, OWNER, pin, "withdraw")
        assert (
            await controls.change(svc, OWNER, cmd, workshop=empty_workshop)
        ).state == "withdrawn"
        assert (
            "delete"
            in (
                await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
            ).allowed
        )
        await controls.change(
            svc,
            OWNER,
            await command_for(repo, OWNER, pin, "delete"),
            workshop=empty_workshop,
        )
    await controls.clean_programs(workbench_stores(db))
    async with db() as session:
        repo = WorkbenchRepository(session)
        assert (
            await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        ).state == "deleted"
        _, receipt, active = await repo.program_environment(
            OWNER, pin.source_id, 1, pin.digest
        )
        assert not active and receipt and receipt["state"] == "stopped"
        assert receipt["revision"] == 2
        with pytest.raises(NotFound):
            await repo.program_environment(
                OWNER, pin.source_id, 1, pin.digest, for_submission=True
            )
