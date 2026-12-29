"""A runtime issue can only follow the exact program receipt shared by the reporter."""

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from program_control_fixture import command_for, empty_workshop
from sqlalchemy import text
from test_registry_source_tasks_db import confirm, drive_script, setup
from test_runtime_issues_db import OWNER, call
from test_runtime_issues_db import setup as desk_setup
from test_workbench_ledger_db import db as db

from app.application.dto.runtime_issue import Claim, OriginalReport
from app.application.errors.exceptions import AppException
from app.application.workbench import program_controls as controls
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.registry_sources import SourceDraft
from app.infrastructure.workbench import issue_evidence as reports
from app.infrastructure.workbench import runtime_issues as desk
from app.infrastructure.workbench.issue_programs import check_reported_program
from app.infrastructure.workbench.repository import WorkbenchRepository

USER = UUID(OWNER)


async def case(db, monkeypatch, *, include=True):
    staff, peer, _, _ = await desk_setup(db, monkeypatch)
    sid, req, service, executor = await setup(db, "script")
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            old = await repo.direct_revision(USER, req.source_id, 1, req.digest)
            edit = SourceDraft(
                name="private-second",
                kind="script",
                content="print(2)",
                program_contract=old["program_contract"],
            )
            selected = await repo.register_direct_revision(USER, req.source_id, 2, edit)
        current = req.model_copy(update={"version": 2, "digest": selected["digest"]})
        svc = service(repo)
        task = await confirm(svc, sid, current)
        await drive_script(svc, task)
        await svc.delivery.reconcile_scripts()
        await drive_script(svc, task)
        [opened] = await repo.list_task_events(task, types=("attempt/opened",))
        [action] = await repo.list_task_calls(OWNER, task)
        assert action["status"] == "succeeded"
        target = ProgramTarget(
            source_id=req.source_id, version=2, digest=current.digest
        )
    task = UUID(str(task))
    event = UUID(str(opened["id"]))
    snap = await call(db, reports.preview, USER, task, None, event)
    assert snap.execution and snap.execution.program
    assert snap.execution.program.version == 2
    assert snap.execution.program.call_id == UUID(str(action["id"]))
    assert snap.execution.program.result == "succeeded"
    assert snap.execution.program.python
    assert "private-second" not in snap.model_dump_json()
    report = OriginalReport(
        category="receipt",
        operation_id=uuid4(),
        snapshot=snap.snapshot,
        include_execution=include,
    )
    ack = await call(db, reports.original_report, USER, task, None, report, event)
    await call(
        db, desk.assign, staff, ack.issue_id, Claim(operation_id=uuid4(), revision=1)
    )
    with pytest.raises(AppException):
        await call(db, desk.inspect_issue, peer, ack.issue_id)
    return staff, ack.issue_id, target, executor, edit, action


async def test_lookup_stays_on_shared_v2_without_reading_contents(db, monkeypatch):
    staff, key, pin, executor, edit, action = await case(db, monkeypatch)

    async def no_source(*args, **kwargs):
        pytest.fail("diagnostics must never fetch program text")

    monkeypatch.setattr(WorkbenchRepository, "direct_revision", no_source)

    async def inspect():
        data = await call(db, desk.inspect_issue, staff, key)
        for private in (
            "program_scope",
            "private-second",
            "office",
            "diagnostic",
            str(pin.source_id),
            OWNER,
            "print(2)",
            "result.json",
            pin.digest,
        ):
            assert private not in data.model_dump_json()
        assert data.execution.program.version == 2
        assert data.execution.program.result == "succeeded"
        usage = data.execution.program.usage
        assert (
            usage
            and usage.seconds == "4"
            and usage.container == "ended"
            and not usage.stop_requested
        )
        for private in (
            "job_uid",
            "pod_uid",
            "container_id",
            "0.040000",
            "tariff_digest",
        ):
            assert private not in data.model_dump_json()
        assert data.program_check.receipt == data.execution.program
        return data.program_check.access

    assert await inspect() == "eligible"
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await repo.register_direct_revision(
                USER, pin.source_id, 3, edit.model_copy(update={"name": "newer"})
            )
        assert await inspect() == "eligible"
        for action_name, state in [("disable", "disabled"), ("withdraw", "withdrawn")]:
            cmd = await command_for(repo, USER, pin, action_name)
            await controls.change(
                SimpleNamespace(repo=repo), USER, cmd, workshop=empty_workshop
            )
            assert await inspect() == state
    assert len(executor.calls) == 1
    async with db.begin() as session:
        await session.execute(
            text("""UPDATE workbench_calls SET digest=repeat('0',64) WHERE id=:key"""),
            {"key": action["id"]},
        )
    stale = await call(db, desk.inspect_issue, staff, key)
    assert stale.execution.program.result == "succeeded" and stale.program_check is None


async def test_recheck_rejects_incomplete_scope_and_conflicting_result(db, monkeypatch):
    staff, key, _, executor, _, action = await case(db, monkeypatch)
    async with db() as session:
        facts = await session.scalar(
            text("SELECT facts FROM runtime_issue WHERE id=:key"), {"key": key}
        )

        report = SimpleNamespace(
            facts=facts, owner_id=USER, task_id=action["task_id"], closed_at=True
        )
        assert await check_reported_program(session, report) is None
        report.closed_at = None
        # A historical report with a narrower preview cannot gain new shares.
        shared = facts["execution"]["program"]
        usage = shared.pop("usage")
        limited = await check_reported_program(session, report)
        assert limited and "usage" not in limited.receipt.model_dump()
        shared["usage"] = usage
        original = facts["program_scope"]
        for invalid in (
            None,
            {"attempt": 1},
            {**original, "binding": "x"},
            {**original, "attempt": str(uuid4())},
        ):
            report.facts = {**facts, "program_scope": invalid}
            assert await check_reported_program(session, report) is None
    async with db.begin() as session:
        await session.execute(
            text(
                """UPDATE workbench_calls SET detail=jsonb_set(detail,'{result,exit_code}','true') WHERE id=:key"""
            ),
            {"key": action["id"]},
        )
    unclear = await call(db, desk.inspect_issue, staff, key)
    assert unclear.execution.program.result == "succeeded"
    assert unclear.program_check.receipt.result == "unverified"
    assert unclear.program_check.receipt.python is None
    assert len(executor.calls) == 1


async def test_report_without_consent_never_persists_program_scope(db, monkeypatch):
    staff, key, *_ = await case(db, monkeypatch, include=False)
    async with db() as session:
        facts = await session.scalar(
            text("SELECT facts FROM runtime_issue WHERE id=:key"), {"key": key}
        )
    assert not {"execution", "program_scope"} & set(facts)
    inspected = await call(db, desk.inspect_issue, staff, key)
    assert inspected.execution is None and inspected.program_check is None
