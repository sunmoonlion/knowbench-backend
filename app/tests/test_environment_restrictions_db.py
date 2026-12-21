"""A cloud hold is bound to one incident and fingerprint, never all Python programs."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from program_control_fixture import command_for, empty_workshop
from sqlalchemy import text
from test_issue_programs_db import USER
from test_program_environment_requests_db import draft
from test_program_interventions_db import command, environment_grant, setup
from test_program_selection_db import ready, select
from test_runtime_issues_db import call
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import empty_db as empty_db

from app.application.errors.exceptions import AppException, ForbiddenError
from app.application.workbench import program_controls as controls
from app.application.workbench import program_environment_requests as env
from app.application.workbench import program_interventions as policy
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.program_controls import ProgramImpact, ProgramTarget
from app.infrastructure.workbench import issue_interventions as desk
from app.infrastructure.workbench.repository import WorkbenchRepository


async def register(db, owner, version):
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            row = await repo.register_direct_revision(owner, uuid4(), 1, draft(version))
        return ProgramTarget(**{k: row[k] for k in ProgramTarget.model_fields})


async def test_environment_scope_rechecked_and_owner_decisions_preserved(
    db, monkeypatch
):
    x = await setup(db, monkeypatch)
    grant = environment_grant(x, "suspend_environment")
    reopen = environment_grant(x, "reopen_environment")
    wrong = grant.model_copy(
        update={"target": grant.target.model_copy(update={"fingerprint": "d" * 64})}
    )
    x.auth.workbench_program_interventions = (wrong, reopen)
    assert not (await x.show()).program_check.interventions
    x.auth.workbench_program_interventions = (x.grant, grant)
    page = await x.show()
    assert [p.action for p in page.program_check.interventions] == [
        "suspend",
        "suspend_environment",
    ]
    await x.send(command(page))
    x.auth.workbench_program_interventions = (grant, reopen)
    previous = command(await x.show())
    peer = uuid4()
    other = await register(db, peer, "3.13")
    unaffected = await register(db, peer, "3.12")
    with pytest.raises(AppException) as e:
        await x.send(previous)
    assert e.value.code == "program_preview_changed"
    shown = await x.show()
    [plan] = shown.program_check.interventions
    assert plan.versions == 3 and plan.fingerprint == grant.target.fingerprint
    assert all(str(v) not in shown.model_dump_json() for v in (peer, other.source_id))
    cmd = command(shown)
    x.auth.workbench_program_interventions = (wrong, reopen)
    with pytest.raises(ForbiddenError):
        await x.send(cmd)
    x.auth.workbench_program_interventions = (grant, reopen)
    held = await x.send(cmd)
    assert held.state == "disabled" and held.revision == 1
    assert await call(db, desk.receipt, x.staff, x.key, cmd.operation_id) == held
    assert (await x.show()).program_check.access == "environment_suspended"
    x.offered.assert_not_awaited()
    during = await register(db, peer, "3.13")
    async with db() as session:
        repo = WorkbenchRepository(session)
        view = await controls.preview(repo, peer, other, workshop=empty_workshop)
        assert view.environment_suspended and view.unread and view.latest
        assert (
            view.latest.operation_id != held.operation_id
            and view.latest.action == held.action
        )
        assert str(x.staff.actor_id) not in view.model_dump_json()
        assert not (
            await controls.preview(repo, peer, unaffected, workshop=empty_workshop)
        ).environment_suspended
        fresh = await controls.preview(repo, peer, during, workshop=empty_workshop)
        assert (
            fresh.state == "disabled"
            and fresh.environment_suspended
            and "resume" not in fresh.allowed
        )
        with pytest.raises(NotFound):
            await repo.direct_revision(peer, during.source_id, 1, during.digest)
        await controls.change(
            SimpleNamespace(repo=repo),
            peer,
            await command_for(repo, peer, other, "disable"),
            workshop=empty_workshop,
        )
    lift = command(await x.show())
    x.offered.return_value = False
    with pytest.raises(AppException) as unavailable:
        await x.send(lift)
    assert unavailable.value.code == "program_environment_unavailable"
    x.offered.return_value = True
    released = await x.send(command(await x.show()))
    assert released.state == "active" and released.revision == 2
    assert (await x.show()).program_check.access == "suspended"
    async with db() as session:
        repo = WorkbenchRepository(session)
        view = await controls.preview(repo, peer, other, workshop=empty_workshop)
        assert not view.environment_suspended and view.state == "disabled"
        assert (
            view.latest and view.latest.state == "disabled" and "resume" in view.allowed
        )
        original = await controls.preview(repo, USER, x.pin, workshop=empty_workshop)
        assert original.suspended and not original.environment_suspended
        restored = await controls.preview(repo, peer, during, workshop=empty_workshop)
        assert restored.state == "active" and restored.revision == 1
        assert (
            await session.scalar(
                text("SELECT count(*) FROM workbench_environment_restrictions")
            )
            == 2
        )
    assert len(x.executor.calls) == 1


async def test_reopen_binds_every_version_across_the_provider_lookup(db, monkeypatch):
    x = await setup(db, monkeypatch)
    x.auth.workbench_program_interventions = (
        environment_grant(x, "suspend_environment"),
        environment_grant(x, "reopen_environment"),
    )
    new = command(await x.show())
    first, second = await asyncio.gather(x.send(new), x.send(new))
    assert first == second
    with pytest.raises(AppException) as conflict:
        await x.send(new.model_copy(update={"reason": "不同事由"}))
    assert conflict.value.code == "operation_conflict"

    async def change_after_review(_):
        await register(db, uuid4(), "3.13")
        return True

    x.offered.side_effect = change_after_review
    with pytest.raises(AppException) as changed:
        await x.send(command(await x.show()))
    assert changed.value.code == "program_preview_changed"
    current = (await x.show()).program_check
    assert (
        current.access == "environment_suspended"
        and current.interventions[0].versions == 3
    )
    async with db() as session:
        for t, n in (
            ("workbench_environment_restrictions", 1),
            ("workbench_program_interventions", 1),
            ("workbench_program_notices", 2),
        ):
            assert await session.scalar(text(f"SELECT count(*) FROM {t}")) == n
    assert len(x.executor.calls) == 1


async def restrict(db, image, revision, versions):
    fp = image.fingerprint()
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            assert (
                await repo.environment_revision(fp, lock=True, exclusive=True)
                == revision
            )
            facts = await repo.environment_impact(fp, lock=True)
            assert facts.get("versions", (0,))[0] == versions
            await repo.restrict_environment(
                uuid4(),
                SimpleNamespace(
                    revision=revision,
                    action="suspend_environment"
                    if revision % 2 == 0
                    else "reopen_environment",
                    version=2,
                    preview="e" * 64,
                ),
                "a" * 64,
                SimpleNamespace(
                    fingerprint=fp,
                    versions=versions,
                    impact=ProgramImpact(
                        frozen=0,
                        guaranteed=0,
                        tasks=0,
                        calls=0,
                        unsettled=0,
                        requests=0,
                        unverified=False,
                    ),
                ),
            )


async def test_select_rechecks_hold_after_offer_and_recovery_preserves_binding(
    empty_db, monkeypatch
):
    db = empty_db
    owner, cmd, access, executor, image = await ready(db, monkeypatch)

    async def held(offered):
        assert offered == image
        await restrict(db, image, 0, 0)
        return True

    executor.offers.side_effect = held
    with pytest.raises(StaleStateVersion):
        await select(db, owner, cmd, access, executor)
    executor.offers.reset_mock(side_effect=True)
    async with db() as session:
        svc = SimpleNamespace(
            repo=WorkbenchRepository(session),
            program_access=(access,),
            script_executor=executor,
        )
        view = await env.get_for_revision(svc, owner, cmd.source_id, 1, cmd.digest)
        assert view["choice"].suspended and not view["choice"].available
    with pytest.raises(StaleStateVersion):
        await select(db, owner, cmd, access, executor)
    executor.offers.assert_not_awaited()
    await restrict(db, image, 1, 0)
    selected = await select(db, owner, cmd, access, executor)
    await restrict(
        db, image.model_copy(update={"image_digest": "sha256:" + "f" * 64}), 0, 0
    )
    target = ProgramTarget(source_id=cmd.source_id, version=2, digest=cmd.digest)
    async with db() as session:
        assert (
            await controls.preview(
                WorkbenchRepository(session), owner, target, workshop=empty_workshop
            )
        ).state == "active"
    await restrict(db, image, 2, 1)
    assert await select(db, owner, cmd, access, executor) == selected
    async with db() as session:
        repo = WorkbenchRepository(session)
        assert (
            await controls.preview(repo, owner, target, workshop=empty_workshop)
        ).environment_suspended
        assert not (
            await controls.preview(
                repo,
                owner,
                target.model_copy(update={"version": 1}),
                workshop=empty_workshop,
            )
        ).environment_suspended
        shown = SimpleNamespace(fingerprint=cmd.fingerprint, versions=1)
        assert (
            await policy._check_bindings(repo, SimpleNamespace(image=image), shown)
            == image
        )
    executor.start.assert_not_awaited()
