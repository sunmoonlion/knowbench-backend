"""Only a fresh decision about one exact version can affect dispatch."""

import asyncio
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from program_control_fixture import command_for, empty_workshop
from sqlalchemy import text
from test_formal_execution_db import approve, status
from test_formal_script_execution_db import script_setup
from test_registry_source_tasks_db import confirm, setup
from test_workbench_ledger_db import OTHER, OWNER
from test_workbench_ledger_db import db as db

from app.application.workbench import program_controls as controls
from app.application.workbench.source_tasks import drive_script, preview, submit
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.source_tasks import TrialApproval
from app.infrastructure.workbench.repository import WorkbenchRepository


def target(req):
    return ProgramTarget(
        source_id=req.source_id, version=req.version, digest=req.digest
    )


async def test_formal_approval_cannot_cross_disable_and_resume(db, monkeypatch):
    request, factory, conductor, executor = await script_setup(db, registered=True)
    source = request.draft.source
    assert source
    await conductor.advance(str(request.run_id))
    action = await status(db, request, factory)
    assert len(action["actions"]) == 1
    monkeypatch.setattr(executor, "offers", AsyncMock(return_value=True), raising=False)
    pin = ProgramTarget(
        source_id=UUID(source.source), version=int(source.version), digest=source.digest
    )
    async with db() as session:
        repo = WorkbenchRepository(session)
        view = await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        assert view.impact.calls == 1 and view.impact.tasks == 1
        for decision in ("disable", "resume"):
            cmd = await command_for(repo, OWNER, pin, decision)
            await controls.change(factory(repo), OWNER, cmd, workshop=empty_workshop)
    with pytest.raises(StaleStateVersion):
        await approve(db, request, factory, action)
    assert executor.calls == []


async def test_disable_resume_never_reauthorizes_queued_or_previously_previewed_work(
    db,
    monkeypatch,
):
    sid, req, service, executor = await setup(db, "script")
    pin = target(req)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        sample = req.model_copy(update={"trial_id": uuid4()})
        draft = await preview(svc, OWNER, sample)
        old = TrialApproval(**sample.model_dump(), basis=draft.basis)
        stale = await command_for(repo, OWNER, pin, "disable")
        tid = await confirm(svc, sid, req)
        with pytest.raises(StaleStateVersion):
            await controls.change(svc, OWNER, stale, workshop=empty_workshop)
        review = await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        assert review.impact.tasks == 1
        assert review.impact.calls == 0 and not review.unread
        cmd = await command_for(repo, OWNER, pin, "disable")
        saved = await controls.change(svc, OWNER, cmd, workshop=empty_workshop)
        assert saved.state == "disabled" and saved.revision == 1
        assert not await repo.direct_registrations(OWNER)
        with pytest.raises(NotFound):
            await preview(svc, OWNER, req)
        resume = await command_for(repo, OWNER, pin, "resume")
        offers = AsyncMock(return_value=False)
        monkeypatch.setattr(executor, "offers", offers, raising=False)
        with pytest.raises(StaleStateVersion):
            await controls.change(svc, OWNER, resume, workshop=empty_workshop)
        offers.return_value = True
        restored = await controls.change(svc, OWNER, resume, workshop=empty_workshop)
        assert restored.state == "active" and restored.revision == 2
        offers.reset_mock()
        assert (
            await controls.change(svc, OWNER, resume, workshop=empty_workshop)
            == restored
        )
        offers.assert_not_awaited()
        assert await controls.receipt(repo, OWNER, cmd.operation_id, seen=True) == saved
        current = await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        assert current.latest == restored and current.unread
        assert (
            await controls.receipt(repo, OWNER, resume.operation_id, seen=True)
            == restored
        )
        assert not (
            await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        ).unread
        with pytest.raises(StaleStateVersion):
            await submit(svc, OWNER, old)
        await drive_script(svc, tid)
        task = await repo.get_task(tid)
        assert task["state"] in ("FAILED", "REJECTED")
        assert executor.calls == []
        assert (await preview(svc, OWNER, req)).program_epoch == 2


async def test_concurrent_decisions_serialize_and_receipts_survive_later_decisions(db):
    _, req, service, _ = await setup(db, "script")
    pin = target(req)
    async with db() as session:
        repo = WorkbenchRepository(session)
        with pytest.raises(NotFound):
            await controls.preview(repo, OTHER, pin, workshop=empty_workshop)
        cmd = await command_for(repo, OWNER, pin, "disable")

    async def change(command):
        async with db() as session:
            return await controls.change(
                service(WorkbenchRepository(session)),
                OWNER,
                command,
                workshop=empty_workshop,
            )

    a, b = await asyncio.gather(change(cmd), change(cmd))
    assert a == b
    with pytest.raises(IdempotencyConflict):
        await change(cmd.model_copy(update={"action": "withdraw"}))
    with pytest.raises(StaleStateVersion):
        await change(cmd.model_copy(update={"operation_id": uuid4()}))
    async with db() as s:
        repo = WorkbenchRepository(s)
        next_cmd = await command_for(repo, OWNER, pin, "withdraw")
    result = await asyncio.gather(
        change(next_cmd),
        change(next_cmd.model_copy(update={"operation_id": uuid4()})),
        return_exceptions=True,
    )
    assert sum(isinstance(x, StaleStateVersion) for x in result) == 1
    assert await change(cmd) == a
    async with db() as s:
        view = await controls.preview(
            WorkbenchRepository(s), OWNER, pin, workshop=empty_workshop
        )
        assert (
            view.state == "withdrawn"
            and view.allowed == ["delete"]
            and view.revision == 2
        )
        for table in ("workbench_program_notices", "workbench_program_changes"):
            assert await s.scalar(text("SELECT count(*) FROM " + table)) == 2


async def test_control_during_container_preparation_withholds_input_and_keeps_charge(
    db,
    monkeypatch,
):
    sid, req, service, executor = await setup(db, "script")
    pin = target(req)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        tid = await confirm(svc, sid, req)
        prepare = executor.prepare
        seen = []

        async def stop_between_steps(*args):
            await prepare(*args)
            async with db() as other:
                peer = WorkbenchRepository(other)
                cmd = await command_for(peer, OWNER, pin, "disable")
                seen.append(
                    (
                        await controls.preview(
                            peer, OWNER, pin, workshop=empty_workshop
                        )
                    ).impact.calls
                )
                await controls.change(
                    service(peer), OWNER, cmd, workshop=empty_workshop
                )

        monkeypatch.setattr(executor, "prepare", stop_between_steps)
        async with asyncio.timeout(10):
            await drive_script(svc, tid)
        assert seen == [1] and not executor.calls
        assert (
            await s.scalar(
                text("SELECT count(*) FROM workbench_calls WHERE status='dispatching'")
            )
            == 1
        )
