"""Responsibility grants are separate from job selection and personal ownership."""

import asyncio
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from test_personal_agents_db import agents as personal
from test_personal_agents_db import individual, no_work, register
from test_runtime_issues_db import call, operator
from test_workbench_ledger_db import db as db

from app.application.dto.special_agent import Change, Profile
from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    ForbiddenError,
    NotFoundError,
)
from app.domain.security.staff_policy import VERSION
from app.infrastructure.workbench import special_agents as agents


async def employee(db):
    person = operator()
    async with db.begin() as s:
        await s.execute(
            text("""
            INSERT INTO auth_user (id,issuer,subject,organization,surface,active)
            VALUES (:id,:iss,:sub,'sunmoon-staff','admin',true)
        """),
            dict(id=person.actor_id, iss=person.issuer, sub=person.subject),
        )
    return person


async def appoint(db, person, app="knowbench", business=None):
    assignment = uuid4()
    async with db.begin() as s:
        await s.execute(
            text("""
            INSERT INTO workbench_special_assignments
            (assignment_id,app,business_id,business_name,responsible,epoch,issuer,subject,policy,
            approval_id,clearance_id,valid_from,valid_until)
            VALUES (:assignment,:app,:business,'维护',:actor,1,:iss,:sub,:policy,:approval,:clearance,
                now()-interval '1 minute',now()+interval '1 day')
        """),
            dict(
                assignment=assignment,
                app=app,
                business=business or uuid4(),
                actor=person.actor_id,
                iss=person.issuer,
                sub=person.subject,
                policy=VERSION,
                approval=uuid4(),
                clearance=uuid4(),
            ),
        )
    return assignment


def draft(scope, name="同名"):
    return Change(
        assignment_id=scope,
        operation_id=uuid4(),
        action="create",
        expected_revision=0,
        profile=Profile(name=name, delivery="指定目录", budget_reference="申请待核"),
    )


def revise(row, name=None):
    return Change(
        assignment_id=row.assignment_id,
        agent_id=row.agent_id,
        expected_revision=row.revision,
        operation_id=uuid4(),
        action="edit" if name else "copy",
        profile=Profile(name=name) if name else None,
    )


@pytest.mark.usefixtures("registration_organizations")
async def test_same_name_private_staff_peer_and_other_app(db, monkeypatch):
    monkeypatch.setattr(agents, "_PAGE", 1)
    a, b, private = await employee(db), await employee(db), await individual(db)
    assert not (await call(db, agents.directory, b)).assignments
    business = uuid4()
    scope = await appoint(db, a, business=business)
    other = await appoint(db, a, "knowlab", business)
    peer = await appoint(db, b, business=business)
    first = (await call(db, agents.save, a, draft(scope))).current
    second = (await call(db, agents.save, a, draft(other))).current
    third = (await call(db, agents.save, b, draft(peer))).current
    own = (await call(db, personal.change, private, register())).current
    assert len({x.agent_id for x in [first, second, third, own]}) == 4
    page = await call(db, agents.directory, a)
    assert page.next and page.items[0].agent_id == second.agent_id
    assert (await call(db, agents.directory, a, page=page.next)).items[
        0
    ].agent_id == first.agent_id
    assert (await call(db, agents.directory, a, scope)).next is None
    assert (await call(db, personal.directory, private)).items == [own]
    for person in (private, b, a.model_copy(update={"roles": ("knowbench.manager",)})):
        with pytest.raises(ForbiddenError):
            await call(db, agents.directory, person, scope)
        with pytest.raises(ForbiddenError):
            await call(db, agents.save, person, draft(scope))
    for wrong in (own, second, third):
        with pytest.raises(NotFoundError):
            await call(db, agents.detail, a, scope, wrong.agent_id)
        with pytest.raises(NotFoundError):
            await call(
                db,
                agents.save,
                a,
                revise(first).model_copy(update={"agent_id": wrong.agent_id}),
            )
    await no_work(db)


async def test_receipt_race_copy_and_withdrawal(db):
    staff = await employee(db)
    scope = await appoint(db, staff)
    req = draft(scope)
    first, twin = await asyncio.gather(
        *(call(db, agents.save, staff, req) for _ in range(2))
    )
    assert first == twin
    row = first.current
    assert (
        row.execution == "not_open"
        and not row.entry_points
        and "matters" in row.missing
    )
    assert row.plan_check == row.budget_check == "unverified"
    copy = (await call(db, agents.save, staff, revise(row))).current
    assert copy.agent_id != row.agent_id and copy.profile.name == row.profile.name
    assert not copy.profile.delivery and not copy.profile.budget_reference
    with pytest.raises(ConcurrencyConflictError):
        await call(
            db,
            agents.save,
            staff,
            req.model_copy(update={"profile": Profile(name="不同")}),
        )
    race = await asyncio.gather(
        *(call(db, agents.save, staff, revise(row, x)) for x in ["一", "二"]),
        return_exceptions=True,
    )
    assert sum(isinstance(x, ConcurrencyConflictError) for x in race) == 1
    current = await call(db, agents.detail, staff, scope, row.agent_id)
    assert current.revision == 2
    replay = await call(db, agents.save, staff, req)
    assert replay.saved == first.saved and replay.current == current
    assert await call(db, agents.receipt, staff, scope, req.operation_id) == replay
    with pytest.raises(ConcurrencyConflictError):
        await call(db, agents.save, staff, revise(row))
    await call(db, agents.withdraw, staff.actor_id)
    assert not (await call(db, agents.directory, staff)).items
    for method, args in [
        (agents.save, (req,)),
        (agents.save, (revise(current, "撤岗后"),)),
        (agents.receipt, (scope, req.operation_id)),
        (agents.detail, (scope, row.agent_id)),
    ]:
        with pytest.raises(ForbiddenError):
            await call(db, method, staff, *args)
    async with db() as s:
        assert (
            await s.scalar(text("SELECT count(*) FROM workbench_special_agents")) == 2
        )
        for table in ("workbench_special_notices", "workbench_special_revisions"):
            assert await s.scalar(text(f"SELECT count(*) FROM {table}")) == 3
    await no_work(db)


async def test_appointment_not_reused_by_another_epoch_or_policy(db):
    staff = await employee(db)
    scope = await appoint(db, staff)
    for condition in (
        "epoch=2",
        "policy='old'",
        "subject='other'",
        "issuer='other'",
        "valid_until=now()",
    ):
        async with db.begin() as s:
            await s.execute(
                text(
                    f"UPDATE workbench_special_assignments SET {condition} WHERE assignment_id=:id"
                ),
                dict(id=scope),
            )
        with pytest.raises(ForbiddenError):
            await call(db, agents.save, staff, draft(scope))
        scope = await appoint(db, staff)
    async with db.begin() as s:
        for enabled in (False, True):
            await s.execute(
                text("UPDATE auth_user SET active=:enabled WHERE id=:actor"),
                dict(actor=staff.actor_id, enabled=enabled),
            )
        assert (
            await s.scalar(
                text("SELECT session_epoch FROM auth_user WHERE id=:actor"),
                dict(actor=staff.actor_id),
            )
            == 3
        )
    with pytest.raises(ForbiddenError):
        await call(db, agents.save, staff, draft(scope))
    assert not (
        await call(db, agents.directory, staff.model_copy(update={"session_epoch": 3}))
    ).assignments
    await no_work(db)


def test_no_owner_entry_or_approval_from_browser():
    raw = draft(uuid4()).model_dump()
    for extra in (
        "app",
        "business_id",
        "responsible",
        "approval_id",
        "entry_points",
        "state",
        "execution",
    ):
        with pytest.raises(ValidationError):
            Change.model_validate({**raw, extra: "forged"})
    for extra in (
        "credential",
        "approval",
        "memory",
        "prompt",
        "agent_target",
        "budget_approved",
    ):
        with pytest.raises(ValidationError):
            Profile.model_validate({"name": "x", extra: "forged"})


async def test_live_directory_loss_is_distinct_from_outage_or_another_job(
    db, monkeypatch
):
    from types import SimpleNamespace

    from app.application.errors.exceptions import ServiceUnavailableError
    from app.domain.security import BrowserSession
    from app.interfaces.http.middleware import auth

    staff = await employee(db)
    scope = await appoint(db, staff)
    req = draft(scope)
    assigned = await call(db, agents.save, staff, req)
    session = BrowserSession(
        principal=staff, selected_job="knowbench.operations", csrf_token="x" * 32
    )
    roles = None

    async def lookup(*args, **kwargs):
        if roles is None:
            raise ServiceUnavailableError("directory unavailable")
        return roles

    monkeypatch.setattr(auth, "directory_staff", lookup)
    monkeypatch.setattr(
        auth, "get_postgres", lambda: SimpleNamespace(session_factory=db)
    )

    async def recheck():
        return await auth.live_staff(session, None, authority=None, session_id="test")

    with pytest.raises(ServiceUnavailableError):
        await recheck()
    roles = ("knowbench.operations", "knowbench.runtime")
    await recheck()
    assert await call(db, agents.receipt, staff, scope, req.operation_id) == assigned
    roles = ("knowbench.operations",)
    await recheck()
    roles = ("knowbench.runtime",)
    await recheck()
    with pytest.raises(ForbiddenError):
        await call(db, agents.save, staff, req)
    assert not (await call(db, agents.directory, staff)).assignments
    await no_work(db)
