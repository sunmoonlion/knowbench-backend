"""Two owners, concurrent saves and revocation on real PostgreSQL."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from test_runtime_issues_db import call, operator
from test_workbench_ledger_db import db as db

from app.application.dto.personal_agent import Change, Profile
from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    ForbiddenError,
    NotFoundError,
)
from app.infrastructure.workbench import personal_agents as agents

pytestmark = pytest.mark.usefixtures("registration_organizations")


async def individual(factory, actor=None, *, organization="sunmoonai"):
    user = operator().model_copy(
        update={"surface": "web", "roles": (), "actor_id": actor or uuid4()}
    )
    async with factory.begin() as session:
        await session.execute(
            text("""
            INSERT INTO auth_user (id,issuer,subject,organization,surface,active)
            VALUES (:id,:iss,:sub,:organization,'web',true)
        """),
            dict(
                id=user.actor_id,
                iss=user.issuer,
                sub=user.subject,
                organization=organization,
            ),
        )
    return user


def register(name="同名", op=None):
    return Change(
        action="create",
        operation_id=op or uuid4(),
        expected_revision=0,
        profile=Profile(name=name, duty="专家委托和即时编排也不自动勾选"),
    )


def act(agent, action, profile=None, op=None):
    return Change(
        action=action,
        agent_id=agent.agent_id,
        expected_revision=agent.revision,
        operation_id=op or uuid4(),
        profile=profile,
    )


async def no_work(factory):
    async with factory() as s:
        for table in (
            "workbench_sessions",
            "workbench_tasks",
            "workbench_commands",
            "workbench_calls",
            "workbench_budget_ledger",
            "agent_runs",
            "workbench_sandbox_leases",
            "agent_execution_leases",
        ):
            assert not await s.scalar(text(f"SELECT count(*) FROM {table}")), table


async def test_only_current_web_organizations_can_use_private_registrations(
    db, registration_organizations
):
    from app.infrastructure.workbench import collaboration_rules

    member = await individual(db, organization="alternate-web")
    original = await individual(db)
    staff = await individual(db, organization="sunmoon-staff")
    settings = registration_organizations
    settings.web_casdoor_organizations = "sunmoonai,alternate-web"
    receipt = await call(db, agents.change, member, register())
    assert (await call(db, agents.directory, member)).items == [receipt.current]
    await call(db, collaboration_rules.settings, member)
    settings.web_casdoor_organizations = "alternate-web,sunmoon-staff"
    for denied in (original, staff):
        for handler in (agents.directory, collaboration_rules.settings):
            with pytest.raises(ForbiddenError):
                await call(db, handler, denied)
        with pytest.raises(ForbiddenError):
            await call(db, agents.change, denied, register())
    settings.web_casdoor_organizations = "sunmoonai"
    with pytest.raises(ForbiddenError):
        await call(db, agents.receipt, member, "create", receipt.operation_id)
    await no_work(db)


async def test_owner_scoped_search_cursor_and_session_revocation(db, monkeypatch):
    monkeypatch.setattr(agents, "_PAGE", 2)
    a, b = await individual(db), await individual(db)
    original = register()
    first = await call(db, agents.change, a, original)
    other = await call(db, agents.change, b, original)
    duplicate = await call(db, agents.change, a, register())
    newest = await call(db, agents.change, a, register("研究%"))
    assert first.saved != other.saved
    assert (await call(db, agents.directory, b)).items == [other.current]
    page = await call(db, agents.directory, a)
    assert page.items == [newest.current, duplicate.current] and page.next
    second = await call(db, agents.directory, a, "", "configured", page.next)
    assert second.items == [first.current] and second.next is None
    assert (await call(db, agents.directory, a, "%")).items == [newest.current]
    assert not (await call(db, agents.directory, a, "_")).items
    assert len((await call(db, agents.directory, a, " 专家 ")).items) == 2
    assert not (await call(db, agents.directory, a, "", "disabled")).items
    with pytest.raises(NotFoundError):
        await call(db, agents.detail, b, first.saved.agent_id)
    with pytest.raises(NotFoundError):
        await call(db, agents.change, b, act(first.current, "copy"))
    with pytest.raises(NotFoundError):
        await call(db, agents.receipt, b, "create", newest.operation_id)
    for different in (
        {"surface": "admin"},
        {"app": "knowservice"},
        {"subject": b.subject},
        {"issuer": "https://other.invalid"},
        {"session_epoch": 2},
        {"expires_at": datetime.now(UTC) - timedelta(seconds=1)},
    ):
        with pytest.raises(ForbiddenError):
            await call(db, agents.change, a.model_copy(update=different), original)
    async with db.begin() as s:
        for enabled in (False, True):
            await s.execute(
                text("UPDATE auth_user SET active=:enabled WHERE id=:actor"),
                dict(actor=a.actor_id, enabled=enabled),
            )
        assert (
            await s.scalar(
                text("SELECT session_epoch FROM auth_user WHERE id=:actor"),
                dict(actor=a.actor_id),
            )
            == 3
        )
    for method, args in [
        (agents.receipt, ("create", first.operation_id)),
        (agents.change, (original,)),
        (agents.detail, (first.saved.agent_id,)),
        (agents.directory, ()),
    ]:
        with pytest.raises(ForbiddenError):
            await call(db, method, a, *args)
    await no_work(db)


async def test_concurrent_revisions_copy_and_retirement_replay(db):
    who = await individual(db)

    async def save(body):
        return await call(db, agents.change, who, body)

    body = register()
    one, two = await asyncio.gather(save(body), save(body))
    assert (
        one == two == await call(db, agents.receipt, who, "create", body.operation_id)
    )
    assert one.current.profile.scenes == ["chat", "work"]
    assert not one.current.last_used_at and one.current.execution == "not_open"
    with pytest.raises(ConcurrencyConflictError):
        await save(register("不同内容", body.operation_id))
    race = [
        act(one.current, "edit", Profile(name=name, duty="单独说明", scenes=["expert"]))
        for name in ("甲", "乙")
    ]
    results = await asyncio.gather(*(save(c) for c in race), return_exceptions=True)
    assert sum(isinstance(r, ConcurrencyConflictError) for r in results) == 1
    edited = await call(db, agents.detail, who, one.saved.agent_id)
    assert edited.revision == 2 and edited.profile.scenes == ["expert"]
    with pytest.raises(ConcurrencyConflictError):
        await save(act(one.current, "copy"))
    disabled = (await save(act(edited, "disable"))).current
    assert disabled.generation == 2 and disabled.state == "disabled"
    copied = (await save(act(disabled, "copy", op=one.operation_id))).current
    assert copied.profile == edited.profile and copied.agent_id != edited.agent_id
    assert copied.revision == copied.generation == 1 and copied.state == "configured"
    assert not copied.linked_plans and not copied.last_used_at
    restore = act(disabled, "restore")
    resumed = (await save(restore)).current
    assert resumed.generation == 2 and resumed.state == "configured"
    with pytest.raises(ConcurrencyConflictError):
        await save(act(resumed, "retire"))
    stopped = (await save(act(resumed, "disable"))).current
    retire = act(stopped, "retire")
    retired = (await save(retire)).current
    assert retired.revision == 6 and retired.generation == 3 and not retired.actions
    assert (await save(restore)).current == retired == (await save(retire)).current
    replay = await save(body)
    assert replay.saved == one.saved and replay.current == retired
    for command in [
        act(stopped, "edit", edited.profile),
        act(retired, "copy"),
        act(retired, "restore"),
    ]:
        with pytest.raises(ConcurrencyConflictError):
            await save(command)
    async with db() as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM workbench_personal_revisions")
            )
            == 7
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM workbench_personal_notices")
            )
            == 4
        )
        assert (
            await session.scalar(
                text(
                    "SELECT count(*) FROM workbench_personal_revisions WHERE source_revision=3"
                )
            )
            == 1
        )
    await no_work(db)


def test_no_extra_authority_or_implicit_target():
    for extra in (
        "owner_id",
        "agent_target",
        "credentials",
        "memory",
        "platform",
        "roles",
        "model",
    ):
        with pytest.raises(ValidationError):
            Change.model_validate(dict(register().model_dump(), **{extra: "forged"}))
        with pytest.raises(ValidationError):
            Profile.model_validate(dict(name="A", duty="B", **{extra: "forged"}))
    for value in (["chat", "chat"], ["default"]):
        with pytest.raises(ValidationError):
            Profile.model_validate(dict(name="A", duty="B", scenes=value))
