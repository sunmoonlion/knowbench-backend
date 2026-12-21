"""A runtime assignment does not grant the right to suspend or reopen a program."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from program_control_fixture import command_for, empty_workshop
from sqlalchemy import text
from test_issue_programs_db import USER, case
from test_registry_source_tasks_db import confirm
from test_registry_source_tasks_db import setup as registry_setup
from test_runtime_issues_db import call, operator
from test_workbench_ledger_db import db as db

from app.application.dto.runtime_issue import InterventionCommand
from app.application.errors.exceptions import AppException, ForbiddenError
from app.application.workbench import program_controls as controls
from app.application.workbench.source_tasks import drive_script, preview
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.program_controls import (
    EnvironmentGrant,
    EnvironmentTarget,
    InterventionGrant,
)
from app.domain.workbench.script_contract_generated import program_baseline
from app.infrastructure.workbench import issue_interventions as desk
from app.infrastructure.workbench import issue_programs, runtime_issues
from app.infrastructure.workbench.repository import WorkbenchRepository


async def setup(db, monkeypatch):
    staff, key, pin, executor, _, action = await case(db, monkeypatch)
    auth = SimpleNamespace(
        workbench_program_interventions=(), workbench_program_access=()
    )
    for module in (desk, issue_programs):
        monkeypatch.setattr(module, "get_settings", lambda: auth)
    offered = AsyncMock(return_value=True)
    monkeypatch.setattr(
        desk, "configured_executor", lambda _: SimpleNamespace(offers=offered)
    )
    assert staff.actor_id
    grant = InterventionGrant(
        actor_id=staff.actor_id,
        issue_id=key,
        call_id=UUID(str(action["id"])),
        target=pin,
        action="suspend",
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )

    async def show():
        return await call(db, runtime_issues.inspect_issue, staff, key)

    async def send(cmd, *, recheck=None):
        return await call(
            db, desk.decide, staff, key, cmd, recheck=recheck or AsyncMock()
        )

    return SimpleNamespace(
        auth=auth,
        grant=grant,
        staff=staff,
        key=key,
        pin=pin,
        executor=executor,
        offered=offered,
        show=show,
        send=send,
    )


def command(page):
    view = page.program_check.interventions[0]
    original = page.execution.program
    return InterventionCommand(
        operation_id=uuid4(),
        assignment_id=page.assignment_id,
        issue_revision=page.summary.revision,
        call_id=original.call_id,
        version=original.version,
        revision=view.revision,
        preview=view.preview,
        action=view.action,
        reason="核对原报告影响",
    )


async def test_only_exact_authority_can_decide_and_inspect_a_receipt(db, monkeypatch):
    x = await setup(db, monkeypatch)
    assert (await x.show()).program_check.interventions == []
    x.auth.workbench_program_interventions = (x.grant,)
    page = await x.show()
    cmd = command(page)
    assert cmd.action == "suspend"
    for patch in (
        {"actor_id": uuid4()},
        {"call_id": uuid4()},
        {"issue_id": uuid4()},
        {"target": x.pin.model_copy(update={"version": 1})},
        {"action": "reopen"},
        {"expires_at": datetime.now(UTC) - timedelta(seconds=1)},
    ):
        x.auth.workbench_program_interventions = (x.grant.model_copy(update=patch),)
        assert (await x.show()).program_check.interventions == []
        with pytest.raises(ForbiddenError):
            await x.send(cmd)
    x.auth.workbench_program_interventions = (x.grant,)

    async def revoke():
        x.auth.workbench_program_interventions = ()

    with pytest.raises(ForbiddenError):
        await x.send(cmd, recheck=revoke)
    x.auth.workbench_program_interventions = (x.grant,)
    for patch in (
        {"call_id": uuid4()},
        {"assignment_id": uuid4()},
        {"version": 3},
        {"revision": 7},
        {"preview": "0" * 64},
        {"issue_revision": 99},
    ):
        with pytest.raises(AppException) as exc:
            await x.send(cmd.model_copy(update=patch))
        assert exc.value.status_code == 409
    a, b = await asyncio.gather(x.send(cmd), x.send(cmd))
    assert a == b and a.state == "disabled" and a.revision == 1
    assert x.offered.await_count == 0
    with pytest.raises(AppException) as exc:
        await x.send(cmd.model_copy(update={"reason": "different"}))
    assert exc.value.code == "operation_conflict"
    x.auth.workbench_program_interventions = ()
    saved = await call(db, desk.receipt, x.staff, x.key, cmd.operation_id)
    assert saved == a
    with pytest.raises(AppException):
        await call(db, desk.receipt, operator(), x.key, cmd.operation_id)
    async with db() as session:
        repo = WorkbenchRepository(session)
        view = await controls.preview(repo, USER, x.pin, workshop=empty_workshop)
        assert (
            view.latest
            and view.suspended
            and view.unread
            and view.latest.action == "suspend"
        )
        assert view.latest.operation_id != cmd.operation_id
        assert str(x.staff.actor_id) not in view.model_dump_json()
        assert cmd.reason not in view.model_dump_json()
        assert view.allowed == ["disable", "withdraw"]
        with pytest.raises(NotFound):
            await repo.direct_revision(USER, x.pin.source_id, 2, x.pin.digest)
        with pytest.raises(StaleStateVersion):
            await controls.change(
                SimpleNamespace(repo=repo),
                USER,
                await command_for(repo, USER, x.pin, "resume"),
                workshop=empty_workshop,
            )
        owner = await controls.receipt(repo, USER, view.latest.operation_id, seen=True)
        assert owner == view.latest
        assert (
            await controls.preview(repo, USER, x.pin, workshop=empty_workshop)
        ).unread is False
        for t in (
            "workbench_program_changes",
            "workbench_program_notices",
            "workbench_program_interventions",
        ):
            assert await session.scalar(text(f"SELECT count(*) FROM {t}")) == 1
    assert (await x.show()).program_check.access == "suspended"
    assert len(x.executor.calls) == 1


def environment_grant(x, action, image=None):
    return EnvironmentGrant(
        **x.grant.model_dump(exclude={"target", "action"}),
        target=EnvironmentTarget(
            scope="cloud", fingerprint=(image or program_baseline()).fingerprint()
        ),
        action=action,
    )


@pytest.mark.parametrize("environment", [False, True])
async def test_queued_before_suspension_does_not_restart_on_reopening(
    db, monkeypatch, environment
):
    x = await setup(db, monkeypatch)
    x.auth.workbench_program_interventions = (
        x.grant,
        x.grant.model_copy(update={"action": "reopen"}),
    )
    if environment:
        x.auth.workbench_program_interventions = (
            environment_grant(x, "suspend_environment"),
            environment_grant(x, "reopen_environment"),
        )
    prior = command(await x.show())
    sid, template, factory, executor = await registry_setup(db, "script")
    body = template.model_copy(update=x.pin.model_dump())
    async with db() as session:
        task = await confirm(
            factory(WorkbenchRepository(session)),
            sid,
            body,
            operation="queued-before-suspension",
        )
    with pytest.raises(AppException) as changed:
        await x.send(prior)
    assert changed.value.code == "program_preview_changed"
    page = await x.show()
    assert page.program_check.interventions[0].impact.tasks == 1
    await x.send(command(page))
    async with db() as session:
        service = factory(WorkbenchRepository(session))
        with pytest.raises(NotFound):
            await preview(service, str(USER), body)
    await x.send(command(await x.show()))
    async with db() as session:
        repo = WorkbenchRepository(session)
        service = factory(repo)
        await drive_script(service, task)
        assert (await repo.get_task(task))["state"] in ("FAILED", "REJECTED")
        assert (await preview(service, str(USER), body)).program_epoch == 2
    assert not executor.calls
    assert len(x.executor.calls) == 1


@pytest.mark.parametrize("owner_disabled", [False, True])
async def test_reopening_requires_fresh_proof_and_respects_owner_choice(
    db, monkeypatch, owner_disabled
):
    x = await setup(db, monkeypatch)
    x.auth.workbench_program_interventions = (x.grant,)
    if owner_disabled:
        earlier = command(await x.show())
        async with db() as session:
            repo = WorkbenchRepository(session)
            await controls.change(
                SimpleNamespace(repo=repo),
                USER,
                await command_for(repo, USER, x.pin, "disable"),
                workshop=empty_workshop,
            )
        with pytest.raises(AppException) as stale:
            await x.send(earlier)
        assert stale.value.status_code == 409
    suspended = await x.send(command(await x.show()))
    assert suspended.state == "disabled"
    assert (await x.show()).program_check.interventions == []
    grants = (x.grant.model_copy(update={"action": "reopen"}),)
    x.auth.workbench_program_interventions = grants
    page = await x.show()
    assert page.program_check.interventions[0].owner_disabled is owner_disabled
    cmd = command(page)
    assert cmd.action == "reopen"
    x.offered.return_value = False
    with pytest.raises(AppException) as blocked:
        await x.send(cmd)
    assert blocked.value.code == "program_environment_unavailable"

    async def changed(image):
        x.auth.workbench_program_interventions = ()
        return True

    x.offered.side_effect = changed
    with pytest.raises(ForbiddenError):
        await x.send(cmd)
    x.auth.workbench_program_interventions = grants
    x.offered.side_effect = None
    x.offered.return_value = True
    result = await x.send(cmd)
    assert result.revision == suspended.revision + 1 and result.state == (
        "disabled" if owner_disabled else "active"
    )
    assert await x.send(cmd) == result and x.offered.await_count == 3
    page = await x.show()
    assert page.program_check.access == ("disabled" if owner_disabled else "eligible")
    assert page.program_check.receipt == page.execution.program
    async with db() as session:
        repo = WorkbenchRepository(session)
        view = await controls.preview(repo, USER, x.pin, workshop=empty_workshop)
        assert (
            view.latest
            and not view.suspended
            and view.state == result.state
            and view.latest.action == "reopen"
        )
        assert view.latest.state == view.state
        if not owner_disabled:
            with pytest.raises(StaleStateVersion):
                await repo.program_epoch(
                    USER,
                    x.pin,
                    task_id=await session.scalar(
                        text("SELECT task_id FROM workbench_calls WHERE id=:call"),
                        dict(call=x.grant.call_id),
                    ),
                )
    assert len(x.executor.calls) == 1
