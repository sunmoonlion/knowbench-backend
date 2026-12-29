"""Stopping a method without final usage must not release unknown expenditure."""

import asyncio
from decimal import Decimal

import pytest
from test_workbench_ledger_db import OWNER, handover, seed
from test_workbench_ledger_db import db as db

from app.application.workbench.ledger import Ledger
from app.domain.workbench.ai_roles import EXECUTOR, NO_AI
from app.domain.workbench.errors import BudgetExhausted, IdempotencyConflict
from app.domain.workbench.models import InteractionPrompt
from app.domain.workbench.states import AttemptState, TaskState, WaitingReason
from app.infrastructure.workbench.repository import WorkbenchRepository


def bounded_turn(maximum, turn_id):
    from app.domain.workbench.capabilities import digest
    from app.domain.workbench.instruction_requests import InstructionRoute
    from app.domain.workbench.pricing import Price, PriceList

    route = InstructionRoute(
        "fixture", "model", "https://example.test/v1", maximum - 1, 1
    )
    price = Price(*([Decimal("1000000")] * 4))
    from uuid import uuid4

    return {
        "model": route.model,
        "model_provider": route.provider,
        "instruction_quote": {
            **route.quote(PriceList("fixture", "CNY", {("fixture", "model"): price})),
            "credential_id": str(uuid4()),
            "credential_revision": 1,
            "model_source": "task",
            "role_version": EXECUTOR.version,
        },
        "instruction_request": {
            "turn_id": turn_id,
            "output_tokens": 1,
            "digest": digest({"max_output_tokens": 1}),
        },
        "runtime_turn_id": turn_id,
    }


async def pending(db, *, bounded=False):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        task = (await led.handover(handover(sid, budget="10"), owner_actor_id=OWNER))[
            "task_id"
        ]
        await led.transition(task, TaskState.VALIDATING)
        await led.transition(task, TaskState.QUEUED)
        attempt = (
            await led.open_attempt(
                task,
                human_role="not_required",
                ai_role=EXECUTOR if bounded else NO_AI,
                step_id="one",
                step_version="1",
                reserve=Decimal("6"),
                meta=bounded_turn(6, "pending-turn") if bounded else None,
            )
        )["attempt_id"]
        await led.attempt_transition(attempt, AttemptState.RUNNING)
        await led.attempt_transition(
            attempt,
            AttemptState.FAILED,
            failure_code="method_permission_revoked",
            retryable=True,
            turn_id="pending-turn",
            usage_pending=True,
        )
        return sid, task, attempt


async def test_unreported_usage_keeps_own_reservation_and_blocks_overspend(db):
    sid, task, attempt = await pending(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        snapshot = await repo.get_attempt(attempt)
        assert snapshot["refs"]["usage_pending"] == {
            "turn_id": "pending-turn",
            "reserved": "6",
        }
        assert snapshot["turn_ids"] == []
        assert (await repo.get_task(task))["budget"]["reserved"] == "6"
        with pytest.raises(BudgetExhausted):
            await led.open_attempt(
                task,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="two",
                step_version="1",
                reserve=Decimal("5"),
            )
        events = await repo.list_events(session_id=sid)
        closed = [e for e in events if e["type"] == "attempt/state"][-1]
        assert closed["payload"]["cost_status"] == "pending"
        assert closed["payload"]["consumed"] is None


@pytest.mark.parametrize("amount", [Decimal("0"), Decimal("3")])
async def test_final_receipt_is_exact_and_idempotent_without_releasing_other_attempt(
    db, amount
):
    _, task, attempt = await pending(db, bounded=True)
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        next_attempt = (
            await led.open_attempt(
                task,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="two",
                step_version="1",
                reserve=Decimal("4"),
            )
        )["attempt_id"]
        with pytest.raises(IdempotencyConflict):
            await led.turn_meter.record_late_cost(
                task,
                attempt_id=attempt,
                consumed=amount,
                tokens={},
                turn_id="wrong-turn",
            )
        assert Decimal((await repo.get_task(task))["budget"]["reserved"]) == 10

    async def reconcile():
        async with db() as s:
            from app.application.workbench.instruction_requests import (
                record_instruction_receipt,
            )
            from app.domain.workbench.pricing import Usage

            await record_instruction_receipt(
                WorkbenchRepository(s),
                OWNER,
                task,
                attempt,
                turn_id="pending-turn",
                response_id="late-instruction",
                usage=Usage(input=int(amount)),
            )

    await asyncio.gather(reconcile(), reconcile())
    async with db() as s:
        repo = WorkbenchRepository(s)
        budget = (await repo.get_task(task))["budget"]
        assert Decimal(budget["used"]) == amount
        assert Decimal(budget["reserved"]) == Decimal("4")
        assert str((await repo.get_task(task))["active_attempt_id"]) == next_attempt
        snapshot = await repo.get_attempt(attempt)
        assert snapshot["turn_ids"] == ["pending-turn"]
        assert "usage_pending" not in snapshot["refs"]


async def test_partial_current_attempt_consumption_cannot_take_another_pending_reserve(
    db,
):
    _, task, _ = await pending(db, bounded=True)
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        second = (
            await led.open_attempt(
                task,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="two",
                step_version="1",
                reserve=Decimal("4"),
            )
        )["attempt_id"]
        await led.attempt_transition(second, AttemptState.RUNNING)
        await led.attempt_transition(
            second, AttemptState.SUSPENDED, consumed=Decimal("2"), turn_id="second-1"
        )
        await led.attempt_transition(second, AttemptState.RUNNING)
        await led.attempt_transition(
            second, AttemptState.FAILED, consumed=Decimal("3"), turn_id="second-2"
        )
        budget = (await repo.get_task(task))["budget"]
        assert Decimal(budget["reserved"]) == Decimal("6")
        assert Decimal(budget["used"]) == Decimal("5")


async def test_partial_report_above_original_reserve_cannot_leave_spendable_budget(db):
    _, task, _ = await pending(db, bounded=True)
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        second = (
            await led.open_attempt(
                task,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="two",
                step_version="1",
                reserve=Decimal("4"),
            )
        )["attempt_id"]
        await led.attempt_transition(second, AttemptState.RUNNING)
        await led.attempt_transition(
            second,
            AttemptState.FAILED,
            turn_id="partial-turn",
            usage_pending=True,
            pending_cost=Decimal("7"),
        )
        budget = (await repo.get_task(task))["budget"]
        assert Decimal(budget["reserved"]) == Decimal("13")
        assert Decimal(budget["used"]) == 0
        with pytest.raises(BudgetExhausted):
            await led.open_attempt(
                task,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="three",
                step_version="1",
                reserve=Decimal("1"),
            )


@pytest.mark.parametrize("cancel", [True, False])
async def test_revocation_cancel_and_unattended_close_preserve_unknown_usage(
    db, cancel
):
    _, task, _ = await pending(db, bounded=True)
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        second = (
            await led.open_attempt(
                task,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="two",
                step_version="1",
                reserve=Decimal("4"),
                meta={
                    "permission_revocation": {"context": "step"},
                    "runtime_turn_id": "cancel-turn",
                    "usage_observed": {"estimated_cost": "5", "complete": False},
                },
            )
        )["attempt_id"]
        await led.attempt_transition(second, AttemptState.RUNNING)
        if cancel:
            await led.request_cancel(task, control="runtime", owner_actor_id=OWNER)
        else:
            current = await repo.get_task(task)
            await led.settle_unattended(
                task,
                expected_version=current["state_version"],
                reason={},
                stopped=False,
            )
        snapshot = await repo.get_attempt(second)
        assert snapshot["refs"]["usage_pending"]["turn_id"] == "cancel-turn"
        assert snapshot["refs"]["usage_pending"]["reserved"] == "5"
        assert snapshot["turn_ids"] == []
        budget = (await repo.get_task(task))["budget"]
        assert Decimal(budget["reserved"]) == Decimal("11")
        assert Decimal(budget["used"]) == 0


async def test_late_partial_usage_increases_hold_without_claiming_final_cost(db):
    _, task, attempt = await pending(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        for _ in range(2):
            await led.turn_meter.observe_pending_usage(
                task,
                attempt_id=attempt,
                turn_id="pending-turn",
                estimated_cost=Decimal("9"),
                tokens={"input": 100},
            )
        snapshot = await repo.get_attempt(attempt)
        assert snapshot["refs"]["usage_pending"]["reserved"] == "9"
        assert snapshot["refs"]["usage_observed"]["complete"] is False
        assert snapshot["turn_ids"] == []
        budget = (await repo.get_task(task))["budget"]
        assert Decimal(budget["reserved"]) == Decimal("9")
        assert Decimal(budget["used"]) == 0
        with pytest.raises(IdempotencyConflict):
            await led.turn_meter.observe_pending_usage(
                task,
                attempt_id=attempt,
                turn_id="wrong",
                estimated_cost=Decimal("9"),
                tokens={},
            )


async def test_only_explicit_not_started_evidence_releases_an_unbound_hold(db):
    _, task, _ = await pending(db, bounded=True)
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        second = (
            await led.open_attempt(
                task,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="two",
                step_version="1",
                reserve=Decimal("4"),
                meta={"permission_revocation": {"context": "step"}},
            )
        )["attempt_id"]
        await led.request_cancel(task, control="runtime", owner_actor_id=OWNER)
        with pytest.raises(IdempotencyConflict):
            await led.turn_meter.record_late_cost(
                task, attempt_id=second, consumed=Decimal("0"), tokens={}, turn_id=None
            )
        await led.turn_meter.record_late_cost(
            task,
            attempt_id=second,
            consumed=Decimal("0"),
            tokens={},
            turn_id=None,
            not_started=True,
        )
        assert Decimal((await repo.get_task(task))["budget"]["reserved"]) == Decimal(
            "6"
        )
        assert (await repo.get_attempt(second))["refs"]["usage_reconciled"][
            "not_started"
        ] is True


async def test_failed_answer_dispatch_rolls_back_the_question_and_allows_retry(
    db, monkeypatch
):
    from unittest.mock import AsyncMock

    from test_workbench_ledger_db import handover, seed

    from app.application.workbench.interactions import answer_interaction
    from app.domain.workbench.models import InteractionPrompt
    from app.domain.workbench.states import TaskState, WaitingReason

    _, _, sid = await seed(db, kind="expert")
    async with db() as session:
        repo = WorkbenchRepository(session)
        led = Ledger(repo)
        task_id = (await led.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await led.transition(task_id, TaskState.VALIDATING)
        question = await led.open_interaction(
            task_id,
            kind="input",
            waiting_reason=WaitingReason.INPUT,
            prompt=InteractionPrompt(title="资料", question="年度？"),
        )
        arguments = dict(
            token=question["token"], response={"answer": "2025"}, owner_actor_id=OWNER
        )
        with monkeypatch.context() as patch:
            patch.setattr(
                repo,
                "enqueue_command",
                AsyncMock(side_effect=RuntimeError("queue unavailable")),
            )
            with pytest.raises(RuntimeError, match="queue unavailable"):
                await answer_interaction(repo, question["interaction_id"], **arguments)
    async with db() as session:
        repo = WorkbenchRepository(session)
        assert (await repo.get_interaction(question["interaction_id"]))[
            "status"
        ] == "pending"
        assert (await repo.get_task(task_id))["state"] == TaskState.WAITING
        assert (
            await answer_interaction(repo, question["interaction_id"], **arguments)
        )["state"] == TaskState.QUEUED


async def test_final_bill_preserves_unrelated_open_question(db):
    _, task, prior = await pending(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        ledger = Ledger(repo)
        question = await ledger.open_interaction(
            task,
            kind="input",
            waiting_reason=WaitingReason.INPUT,
            prompt=InteractionPrompt(title="核对年度", question="哪一年度？"),
        )
        await ledger.turn_meter.record_late_cost(
            task,
            attempt_id=prior,
            consumed=Decimal("1.25"),
            tokens={},
            turn_id="pending-turn",
        )
        result = await ledger.respond_interaction(
            question["interaction_id"],
            token=question["token"],
            response={"answer": "2025"},
            owner_actor_id=OWNER,
        )
        assert result["state"] == TaskState.QUEUED
        assert (await repo.get_interaction(question["interaction_id"]))[
            "status"
        ] == "consumed"
        assert Decimal((await repo.get_task(task))["budget"]["used"]) == Decimal("1.25")


async def test_charge_after_cancellation_preserves_the_reported_finish_time(db):
    from app.application.workbench.expert_desk import ExpertDesk

    _, task, prior = await pending(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        ledger = Ledger(repo)
        await ledger.request_cancel(task, control="runtime", owner_actor_id=OWNER)
        desk = ExpertDesk(repo)
        first = (await desk.steps(task, owner_actor_id=OWNER))["task"]
        await ledger.turn_meter.record_late_cost(
            task,
            attempt_id=prior,
            consumed=Decimal("1.25"),
            tokens={},
            turn_id="pending-turn",
        )
        final = (await desk.steps(task, owner_actor_id=OWNER))["task"]
        assert first["state"] == final["state"] == "CANCELLED"
        assert (
            first["budget"]["availability_pending"] and first["budget"]["left"] is None
        )
        assert final["budget"]["spent"] == "1.25"
        assert final["budget"]["left"] == "8.75"
        assert "availability_pending" not in final["budget"]
        assert final["ended_at"] == first["ended_at"]


@pytest.mark.parametrize(
    ("turn", "amount", "tokens", "unstarted"),
    [
        ("pending-turn", "2", {"input": 5}, False),
        ("pending-turn", "1", {"input": 6}, False),
        ("other", "1", {"input": 5}, False),
        (None, "0", {}, True),
    ],
)
async def test_late_receipt_requires_same_turn_amount_and_usage(
    db, turn, amount, tokens, unstarted
):
    _, task, attempt = await pending(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        ledger = Ledger(repo)
        await ledger.turn_meter.record_late_cost(
            task,
            attempt_id=attempt,
            turn_id="pending-turn",
            consumed=Decimal("1"),
            tokens={"input": 5},
        )
        with pytest.raises(IdempotencyConflict):
            await ledger.turn_meter.record_late_cost(
                task,
                attempt_id=attempt,
                turn_id=turn,
                consumed=Decimal(amount),
                tokens=tokens,
                not_started=unstarted,
            )
        entries = [e for e in await repo.ledger_list(task) if e["entry"] == "consume"]
        assert len(entries) == 1 and entries[0]["amount"] == 1
        budget = (await repo.get_task(task))["budget"]
        assert Decimal(budget["used"]) == 1 and Decimal(budget["reserved"]) == 0


async def test_estimate_cannot_authorize_spending_the_apparent_remainder(db):
    _, task, _ = await pending(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            scope = await repo.commission_budget(task)
            assert scope.pending == 1 and scope.held == 6
            assert scope.offer("10", "1")["available"] is None
            assert scope.offer("10", "1")["blocked"]
        ledger = Ledger(repo)
        for amount in ("0.01", "4"):
            with pytest.raises(BudgetExhausted):
                await ledger.open_attempt(
                    task,
                    human_role="not_required",
                    ai_role=NO_AI,
                    step_id="paid",
                    step_version="1",
                    reserve=Decimal(amount),
                )
        await ledger.open_attempt(
            task,
            human_role="not_required",
            ai_role=NO_AI,
            step_id="review",
            step_version="1",
            reserve=Decimal("0"),
        )


@pytest.mark.parametrize(
    "damage", ["price", "request", "currency", "insufficient", "released"]
)
async def test_pending_charge_requires_intact_enforced_ceiling_and_hold(db, damage):
    from sqlalchemy import text

    _, task, attempt = await pending(db, bounded=True)
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            before = await repo.commission_budget(task)
            assert Decimal(before.offer("10", "1")["available"]) == 4
            refs = (await repo.get_attempt(attempt))["refs"]
            if damage == "released":
                await repo.ledger_append(
                    task_id=task,
                    attempt_id=attempt,
                    entry="release",
                    amount=Decimal("1"),
                )
            elif damage == "insufficient":
                await session.execute(
                    text(
                        """UPDATE workbench_tasks SET budget=jsonb_set(budget,'{reserved}','"5"') WHERE id=:t"""
                    ),
                    {"t": task},
                )
            else:
                if damage == "price":
                    refs["instruction_quote"]["rates"]["output"] = "2000000"
                if damage == "request":
                    refs["instruction_request"]["output_tokens"] = 2
                if damage == "currency":
                    refs["instruction_quote"]["currency"] = "USD"
                await repo.update_attempt(attempt, refs=refs)
            after = await repo.commission_budget(task)
            assert after.offer("10", "1")["available"] is None
            assert after.offer(None, "1")["blocked"]


async def test_cancel_before_dispatch_rejects_unrelated_final_turn(db):
    from app.application.workbench.turn import TurnResult

    _, task, _ = await pending(db, bounded=True)
    async with db() as session:
        repo = WorkbenchRepository(session)
        ledger = Ledger(repo)
        aid = (
            await ledger.open_attempt(
                task,
                step_id="unsent",
                step_version="1",
                human_role="not_required",
                ai_role=NO_AI,
                reserve=Decimal("3"),
            )
        )["attempt_id"]
        await ledger.request_cancel(task, control="runtime", owner_actor_id=OWNER)
        await ledger.turn_meter.receive(
            task, aid, TurnResult(None, None, {}, not_started=True)
        )
        with pytest.raises(IdempotencyConflict):
            await ledger.turn_meter.record_late_cost(
                task,
                attempt_id=aid,
                turn_id="foreign",
                consumed=Decimal("1"),
                tokens={},
            )
        assert Decimal((await repo.get_task(task))["budget"]["reserved"]) == 6


async def test_unbound_driver_response_only_reconciles_after_its_final_receipt(db):
    from app.application.workbench.turn import TurnResult

    _, task, _ = await pending(db, bounded=True)
    async with db() as session:
        repo = WorkbenchRepository(session)
        ledger = Ledger(repo)
        aid = (
            await ledger.open_attempt(
                task,
                step_id="race",
                step_version="1",
                human_role="not_required",
                ai_role=NO_AI,
                reserve=Decimal("3"),
                meta={"native_dispatch_revision": 0},
            )
        )["attempt_id"]
        await ledger.request_cancel(task, control="runtime", owner_actor_id=OWNER)
        report = TurnResult("paid", None, {"input": 1}, cost=Decimal("2"))
        await ledger.turn_meter.receive(task, aid, report)
        await ledger.turn_meter.receive(task, aid, report)
        before = await repo.get_task(task)
        assert Decimal(before["budget"]["reserved"]) == 9
        assert Decimal(before["budget"]["used"]) == 0
        report.usage_final = True
        await ledger.turn_meter.receive(task, aid, report)
        await ledger.turn_meter.receive(task, aid, report)
        after = await repo.get_task(task)
        assert after["state"] == "CANCELLED"
        assert Decimal(after["budget"]["reserved"]) == 6
        assert Decimal(after["budget"]["used"]) == 2
