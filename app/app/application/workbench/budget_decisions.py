"""The original commission owns the ceiling and each segment retains its own limit."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import InteractionRejected
from app.domain.workbench.models import Budget, InteractionPrompt
from app.domain.workbench.states import TaskState, WaitingReason
from app.domain.workbench.step_view import money

if TYPE_CHECKING:
    from app.application.workbench.ledger import Ledger

MONEY = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,6})?")


async def wait_for_budget(
    ledger: Ledger,
    task_id: str,
    *,
    required: object = None,
    step_id: str | None = None,
    planning: bool = False,
    change: str | None = None,
) -> TaskState:
    """Only editable, unsent work accepts a change to the owner's instructions."""
    options = [{"id": "topup", "label": "增加预算"}]
    if step_id or planning:
        options.append({"id": "adjust", "label": "调整做法"})
    options.extend(
        [
            {"id": "resume_budget", "label": "按原预算继续"},
            {"id": "stop", "label": "结束本单"},
        ]
    )
    await ledger.open_interaction(
        task_id,
        kind="resource",
        waiting_reason=WaitingReason.RESOURCE,
        prompt=InteractionPrompt(
            title="请核对本单预算",
            question="等待核账可保留此单。也可以在原单暂停，已完成的步骤和费用记录会保留。",
            options=options,
            subject={
                "required": None if required is None else money(required),
                "step_id": step_id,
                "planning": planning,
                "change": change,
            },
        ),
    )
    return TaskState.WAITING


async def budget_review(repo: WorkbenchStore, task: dict, it: dict) -> tuple[dict, str]:
    """Recompute under the work lock. Late metering need not advance a task version."""
    local = Budget.model_validate(task["budget"])
    scope = await repo.commission_budget(str(task["id"]))
    subject = it["prompt"]["subject"]
    need = subject.get("required")
    available = scope.available(local)
    blocked = scope.blocked or scope.currency != local.currency
    view = dict(
        work_id=scope.root,
        currency=scope.currency,
        limit=None if scope.ceiling is None else money(scope.ceiling),
        used=money(scope.used),
        reserved=money(scope.held),
        pending=scope.pending,
        segment_limit=None if local.limit is None else money(local.limit),
        segment_used=money(local.used),
        segment_reserved=money(local.reserved),
        left=money(max(Decimal(0), available)) if available.is_finite() else None,
        availability_pending=blocked,
        required=need,
        change=subject.get("change"),
        can_increase=not blocked
        and scope.ceiling is not None
        and not scope.local_pending,
        can_resume=not blocked
        and not scope.local_pending
        and need is not None
        and available >= Decimal(need),
    )
    return view, digest(
        [
            str(it["id"]),
            str(task["id"]),
            str(task["owner_actor_id"]),
            task["control_revision"],
            task["state_version"],
            task["current_step"],
            scope.decision,
            scope.members,
            subject,
            view,
        ]
    )


def _increase(view: dict, body: dict) -> dict:
    raw = body.get("amount")
    if (
        not view["can_increase"]
        or not isinstance(raw, str)
        or not MONEY.fullmatch(raw)
        or Decimal(raw) <= 0
    ):
        raise InteractionRejected("Check the amount and outstanding charges")
    amount = Decimal(raw)
    # The user confirms both ceilings. No new limit is created for an uncapped segment.
    limits = {}
    for key in ("limit", "segment_limit"):
        prior = view[key]
        if prior is None:
            limits[key] = None
            continue
        ceiling = money(Decimal(prior) + amount)
        if not MONEY.fullmatch(ceiling):
            raise InteractionRejected("The new budget exceeds the supported maximum")
        limits[key] = ceiling
    if body.get("answer") != limits or set(body) != {"decision", "amount", "answer"}:
        raise InteractionRejected("Confirm the resulting limits for this commission")
    return limits


async def validate_decision(
    repo: WorkbenchStore,
    task: dict,
    it: dict,
    response: dict,
    submitted: str | None,
) -> dict:
    choice = response.get("decision")
    if not any(option["id"] == choice for option in it["prompt"]["options"]):
        raise InteractionRejected("Unknown budget decision")
    if choice == "stop" and set(response) == {"decision"}:
        return response
    view, snapshot = await budget_review(repo, task, it)
    if not submitted or snapshot != submitted:
        raise InteractionRejected("Review the updated commission budget")
    if choice == "topup":
        limits = _increase(view, response)
        return {
            **response,
            "budget_receipt": {"amount": money(response["amount"]), **limits},
        }
    if (
        choice == "resume_budget"
        and set(response) == {"decision"}
        and view["can_resume"]
    ):
        return response
    if choice == "adjust" and set(response) == {"decision", "answer"}:
        note = response["answer"]
        if (
            isinstance(note, dict)
            and set(note) == {"text"}
            and isinstance(note["text"], str)
            and 0 < len(note["text"].strip()) <= 1000
        ):
            return {"decision": choice, "answer": {"text": note["text"].strip()}}
    raise InteractionRejected("The budget decision is unavailable")


async def apply_decision(
    ledger: Ledger, task: dict, it: dict, response: dict
) -> dict[str, Any]:
    task_id = str(task["id"])
    choice = response["decision"]
    if choice == "stop":
        return await ledger.transition(
            task_id, TaskState.FAILED, reason={"budget": "user ended task"}
        )
    fields: dict[str, Any] = {"active_interaction_id": None}
    reason = {"budget_decision": choice, "interaction": str(it["id"])}
    if choice == "topup":
        amount = Decimal(response["amount"])
        await ledger.repo.increase_commission_limit(task_id, amount)
        await ledger.repo.ledger_append(
            task_id=task_id,
            attempt_id=None,
            entry="topup",
            amount=amount,
            actor_id=str(task["owner_actor_id"]),
        )
        fields["budget"] = {
            **task["budget"],
            "limit": response["answer"]["segment_limit"],
        }
        reason["topup"] = response["amount"]
    # A saved preference is not permission to attempt a paid step. Reopen the
    # decision in this transaction, before task.drive can be scheduled.
    state = await ledger.transition(task_id, TaskState.QUEUED, reason=reason, **fields)
    if choice == "adjust":
        subject = it["prompt"]["subject"]
        await wait_for_budget(
            ledger,
            task_id,
            required=subject["required"],
            step_id=subject["step_id"],
            planning=subject["planning"],
            change=response["answer"]["text"],
        )
        waiting = await ledger.repo.get_task(task_id)
        return {"state": TaskState.WAITING, "state_version": waiting["state_version"]}
    return state
