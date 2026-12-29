"""A budget reply belongs to the owner, original wait and live shared ceiling."""

import asyncio
from decimal import Decimal

import pytest
from test_commission_budget_db import make_lanes
from test_pending_method_usage_db import bounded_turn
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db

from app.application.workbench.budget_decisions import wait_for_budget
from app.application.workbench.expert_desk import ExpertDesk
from app.application.workbench.instruction_requests import record_instruction_receipt
from app.application.workbench.interactions import answer_interaction
from app.application.workbench.ledger import Ledger
from app.domain.workbench.ai_roles import EXECUTOR
from app.domain.workbench.errors import InteractionRejected, NotFound, StaleStateVersion
from app.domain.workbench.pricing import Usage
from app.domain.workbench.states import AttemptState, TaskState
from app.infrastructure.workbench.repository import WorkbenchRepository


async def show(db, tid):
    async with db() as s:
        repo = WorkbenchRepository(s)
        task = await repo.get_task(tid)
        iid = str(task["active_interaction_id"])
        review = await ExpertDesk(repo).review(iid, owner_actor_id=OWNER)
        token = next(
            e["payload"]["token"]
            for e in await repo.list_events(session_id=str(task["session_id"]))
            if e["type"] == "interaction/opened"
            and e["payload"]["interaction_id"] == iid
        )
        return review["subject"]["budget"], dict(
            interaction_id=iid,
            token=token,
            subject_digest=review["subject"]["digest"],
            target_state_version=review["target_state_version"],
        )


async def reply(db, details, response, owner=OWNER):
    async with db() as s:
        return await answer_interaction(
            WorkbenchRepository(s), **details, owner_actor_id=owner, response=response
        )


async def prepare(db, child):
    async with db() as s:
        await wait_for_budget(
            Ledger(WorkbenchRepository(s)), child, required="7", step_id="draft"
        )


async def test_original_wait_two_devices_increase_only_once(db):
    root, child = await make_lanes(db, "10", "3")
    await prepare(db, child)
    view, request = await show(db, child)
    assert view["work_id"] == root and view["left"] == "3.00" and not view["can_resume"]
    topup = {
        "decision": "topup",
        "amount": "4.000001",
        "answer": {"limit": "14.000001", "segment_limit": "7.000001"},
    }
    with pytest.raises(NotFound):
        await reply(db, request, topup, "f08640d9-f91e-497a-b561-885828902ac9")
    with pytest.raises(InteractionRejected):
        await reply(db, {**request, "subject_digest": None}, topup)
    both = await asyncio.gather(
        reply(db, request, topup), reply(db, request, topup), return_exceptions=True
    )
    assert (
        sum(isinstance(r, (InteractionRejected, StaleStateVersion)) for r in both) == 1
    ), both
    assert (
        sum(isinstance(r, dict) and r["state"] == TaskState.QUEUED for r in both) == 1
    )
    async with db() as s:
        repo = WorkbenchRepository(s)
        scope = await repo.commission_budget(root)
        assert scope.ceiling == Decimal("14.000001") and scope.used == scope.held == 0
        assert len(await repo.ledger_list(child)) == 1
        assert not await repo.list_attempts(child)
        assert (await repo.get_task(child))["budget"]["limit"] == "7.000001"


async def test_sibling_receipt_invalidates_confirmation_and_releases_original_budget(
    db,
):
    root, child = await make_lanes(db, "20", "20")
    async with db() as s:
        repo = WorkbenchRepository(s)
        ledger = Ledger(repo)
        a = (
            await ledger.open_attempt(
                root,
                human_role="not_required",
                ai_role=EXECUTOR,
                step_id="work",
                step_version="1",
                reserve=Decimal(20),
                meta=bounded_turn(20, "original"),
            )
        )["attempt_id"]
        await ledger.attempt_transition(a, AttemptState.RUNNING)
        await ledger.attempt_transition(a, AttemptState.FAILED)
    await prepare(db, child)
    pending, old = await show(db, child)
    assert (
        pending["reserved"] == "20.00"
        and pending["left"] == "0.00"
        and pending["pending"] == 1
    )
    with pytest.raises(InteractionRejected):
        await reply(db, old, {"decision": "resume_budget"})
    async with db() as s:
        await record_instruction_receipt(
            WorkbenchRepository(s),
            OWNER,
            root,
            a,
            turn_id="original",
            response_id="final",
            usage=Usage(input=12),
        )
    with pytest.raises(InteractionRejected):
        await reply(
            db,
            old,
            {
                "decision": "topup",
                "amount": "8",
                "answer": {"limit": "28.00", "segment_limit": "28.00"},
            },
        )
    updated, fresh = await show(db, child)
    assert (
        old["interaction_id"] == fresh["interaction_id"]
        and updated["left"] == "8.00"
        and updated["can_resume"]
    )
    result = await reply(db, fresh, {"decision": "resume_budget"})
    assert result["state"] == TaskState.QUEUED
    async with db() as s:
        repo = WorkbenchRepository(s)
        assert not await repo.ledger_list(child)
        assert (await repo.commission_budget(child)).ceiling == 20


async def test_adjustment_changes_neither_ceiling_nor_dispatch_rights(db):
    root, child = await make_lanes(db, "10", "3")
    await prepare(db, child)
    _, old = await show(db, child)
    with pytest.raises(InteractionRejected):
        await reply(db, old, {"decision": "adjust", "answer": {"text": "  "}})
    result = await reply(
        db, old, {"decision": "adjust", "answer": {"text": "先用现有材料"}}
    )
    assert result["state"] == TaskState.WAITING
    changed, fresh = await show(db, child)
    assert changed["change"] == "先用现有材料" and changed["segment_limit"] == "3.00"
    assert changed["limit"] == "10.00" and not changed["can_resume"]
    assert fresh["interaction_id"] != old["interaction_id"]
    async with db() as s:
        repo = WorkbenchRepository(s)
        assert not await repo.ledger_list(child) and not await repo.list_attempts(child)
        assert (await repo.commission_budget(root)).ceiling == 10
