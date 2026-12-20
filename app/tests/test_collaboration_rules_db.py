"""Preferences never grant capabilities or rewrite the terms of accepted work."""

import asyncio
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from test_personal_agents_db import call, individual, no_work
from test_workbench_ledger_db import OWNER, Ledger, WorkbenchRepository, handover, seed
from test_workbench_ledger_db import db as db
from turn_model_fixture import platform_turn

from app.application.dto.collaboration_rules import Proposal, Save
from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    ForbiddenError,
    NotFoundError,
)
from app.application.workbench.collaboration_runtime import (
    assignment_for,
    check_review_rules,
    runtime,
)
from app.application.workbench.session_service import SessionService
from app.domain.workbench.ai_roles import REVIEWER
from app.domain.workbench.collaboration_rules import (
    DEFAULT_RULES,
    CollaborationConflict,
    Mode,
    Preferences,
)
from app.domain.workbench.states import AttemptRole
from app.infrastructure.workbench import collaboration_rules as policy

pytestmark = pytest.mark.usefixtures("registration_organizations")


def proposal(revision, mode: Mode = "single", op=None):
    return Save(
        expected_revision=revision,
        limits_version=1,
        operation_id=op or uuid4(),
        preferences=Preferences(mode=mode, allow_requests=mode == "on_demand"),
    )


async def test_preference_check_and_receipt_have_no_dispatch_authority(db):
    a, b = await individual(db), await individual(db)
    original = await call(db, policy.settings, a)
    assert original.current == DEFAULT_RULES
    assert original.limits.default_only and not original.limits.named_targets
    req = proposal(0)
    draft = Proposal.model_validate(req.model_dump(exclude={"operation_id"}))
    check = await call(db, policy.check, a, draft)
    assert check.issues == ["separate_member_blocked"]
    assert await call(db, policy.settings, a) == original
    first, duplicate = await asyncio.gather(
        call(db, policy.save, a, req), call(db, policy.save, a, req)
    )
    assert first == duplicate == await call(db, policy.settings, a, req.operation_id)
    with pytest.raises(NotFoundError):
        await call(db, policy.settings, b, req.operation_id)
    with pytest.raises(ConcurrencyConflictError):
        await call(db, policy.save, a, proposal(0, "on_demand", req.operation_id))
    with pytest.raises(ConcurrencyConflictError):
        await call(
            db, policy.save, a, proposal(1).model_copy(update={"limits_version": 2})
        )
    assert (await call(db, policy.settings, b)) == original
    second = proposal(1, "on_demand")
    result = await asyncio.gather(
        call(db, policy.save, a, second),
        call(db, policy.save, a, proposal(1)),
        return_exceptions=True,
    )
    assert sum(isinstance(x, ConcurrencyConflictError) for x in result) == 1
    stale = await call(db, policy.check, a, draft)
    assert "revision_changed" in stale.issues
    receipt = await call(db, policy.save, a, req)
    assert receipt.saved == first.saved and receipt.current.revision == 2
    async with db.begin() as s:
        assert (
            await s.scalar(text("select count(*) from workbench_collaboration_rules"))
            == 2
        )
        await s.execute(
            text("UPDATE auth_user SET active=false WHERE id=:id"), dict(id=a.actor_id)
        )
    for method, args in [
        (policy.check, (draft,)),
        (policy.settings, (req.operation_id,)),
        (policy.save, (req,)),
    ]:
        with pytest.raises(ForbiddenError):
            await call(db, method, a, *args)
    await no_work(db)


async def test_old_command_and_same_id_keep_original_rules(db):
    who = await individual(db, UUID(OWNER))
    _, _, sid = await seed(db)

    async def submit(request_id):
        async with db() as s:
            _, receipt = await platform_turn(
                SessionService(WorkbenchRepository(s)), sid, OWNER, "same", request_id
            )
            return receipt["command_id"]

    await call(db, policy.save, who, proposal(0))
    first = await submit("a")
    await call(db, policy.save, who, proposal(1, "on_demand"))
    assert await submit("a") == first
    second = await submit("b")
    assert first != second
    async with db() as s:
        terms = dict(
            (
                await s.execute(
                    text("""
            SELECT payload->>'request_id',payload->'agent_dispatch'->'collaboration'
            FROM workbench_commands
        """)
                )
            ).all()
        )
    assert terms["a"]["revision"] == 1 and terms["a"]["mode"] == "single"
    assert terms["b"]["revision"] == 2 and terms["b"]["mode"] == "on_demand"


@pytest.mark.parametrize("original_solo", [True, False])
async def test_either_original_or_current_solo_prevents_a_separate_member(
    db, original_solo
):
    who = await individual(db, UUID(OWNER))
    _, _, sid = await seed(db, kind="expert")
    if original_solo:
        await call(db, policy.save, who, proposal(0))
    async with db() as s:
        repo = WorkbenchRepository(s)
        tid = (await Ledger(repo).handover(handover(sid), owner_actor_id=OWNER))[
            "task_id"
        ]
        first, _ = await assignment_for(repo, tid)
        assert first and first.collaboration
        assert first.collaboration.revision == int(original_solo)
        if not original_solo:
            await check_review_rules(repo, await repo.get_task(tid))
    await call(
        db, policy.save, who, proposal(1, "on_demand") if original_solo else proposal(0)
    )
    async with db() as s:
        repo = WorkbenchRepository(s)
        assigned, _ = await assignment_for(repo, tid)
        assert assigned == first
        task = await repo.get_task(tid)
        with pytest.raises(CollaborationConflict):
            await check_review_rules(repo, task)
        with pytest.raises(CollaborationConflict):
            await runtime.attempt_assignment(
                repo,
                task,
                AttemptRole.execute,
                {
                    "instruction_quote": {
                        "provider": "kimi",
                        "model": "kimi-k3",
                        "role_version": REVIEWER.version,
                        "credential_id": str(uuid4()),
                        "credential_revision": 1,
                        "model_source": "task",
                    },
                    "review_member": "independent",
                    "review_phase": "blind",
                },
                human_role="not_required",
                ai_role=REVIEWER,
            )
        self_check = await runtime.attempt_assignment(
            repo,
            task,
            AttemptRole.acceptance,
            {},
            human_role="not_required",
            ai_role=REVIEWER,
        )
        assert self_check["agent_dispatch"]["participant_id"] == first.participant_id
        assert Decimal(task["budget"]["reserved"]) == 0
        assert not await s.scalar(text("select count(*) from workbench_calls"))


def test_no_policy_can_choose_an_identity_or_expand_platform_limits():
    original = proposal(0).model_dump()
    for extra in (
        "owner_id",
        "budget",
        "agent_id",
        "participant_id",
        "external",
        "delegation_depth",
        "parallel_agents",
        "automatic_reassignment",
    ):
        with pytest.raises(ValidationError):
            Save.model_validate({**original, extra: "forged"})
        with pytest.raises(ValidationError):
            Preferences.model_validate({**original["preferences"], extra: True})
    with pytest.raises(ValidationError):
        Preferences.model_validate({"mode": "single", "allow_requests": True})
