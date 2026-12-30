"""Reserve and settle one script invocation in the existing root Task budget."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import BudgetExhausted, IdempotencyConflict
from app.domain.workbench.models import Budget


async def _locked(
    repo: WorkbenchStore, owner: str, call_id: str
) -> tuple[dict[str, Any], dict[str, Any], dict[str, dict[str, Any]]]:
    call = await repo.capability_call(owner, call_id)
    if not call.get("task_id") or not call.get("attempt_id"):
        raise BudgetExhausted("A metered script requires a root task budget")
    task = await repo.get_task(
        str(call["task_id"]), owner_actor_id=owner, for_update=True
    )
    attempt = await repo.get_attempt(str(call["attempt_id"]))
    if str(attempt["task_id"]) != str(task["id"]):
        raise IdempotencyConflict("The metered attempt belongs to a different root")
    call = await repo.capability_call(owner, call_id, lock=True)
    return task, call, await repo.script_budget_entries(call_id)


async def _entry(
    repo: WorkbenchStore,
    task: dict[str, Any],
    call: dict[str, Any],
    kind: Literal["reserve", "consume", "release"],
    amount: Decimal,
    evidence: dict[str, Any],
) -> None:
    await repo.ledger_append(
        task_id=str(task["id"]),
        attempt_id=str(call["attempt_id"]),
        entry=kind,
        amount=amount,
        script_call_id=str(call["id"]),
        script_evidence=evidence,
        note="isolated script execution",
    )


def _reserved_budget(
    task: dict[str, Any],
    call: dict[str, Any],
    entries: dict[str, dict[str, Any]],
    quote: dict[str, Any],
) -> Budget:
    hold = entries.get("reserve")
    budget = Budget.model_validate(task["budget"])
    if (
        hold is None
        or set(entries) != {"reserve"}
        or str(hold["task_id"]) != str(task["id"])
        or str(hold["attempt_id"]) != str(call["attempt_id"])
        or hold["script_evidence"] != quote
        or hold["amount"] != Decimal(quote["maximum"])
        or budget.currency != quote["currency"]
        or budget.reserved < hold["amount"]
    ):
        raise IdempotencyConflict("The approved script reservation changed")
    return budget


async def check_reservation(
    repo: WorkbenchStore,
    task: dict[str, Any],
    call: dict[str, Any],
    *,
    collecting: bool,
) -> None:
    """The caller holds the original task lock. Never reserve the maximum twice."""
    entries = await repo.script_budget_entries(call["id"])
    budget = _reserved_budget(task, call, entries, call["detail"]["script_quote"])
    if not collecting:
        # The maximum is already held. A reduced ceiling can block launch,
        # but cannot invalidate the receipt of work that already ran.
        (await repo.commission_budget(str(task["id"]))).authorize(
            budget, Decimal(0), billable=entries["reserve"]["amount"] > 0
        )


async def reserve(
    repo: WorkbenchStore, owner: str, call_id: str, quote: dict[str, Any]
) -> None:
    """The approved quote and reservation commit before the first billable action."""
    async with repo.transaction():
        task, call, entries = await _locked(repo, owner, call_id)
        if entries:
            if entries["reserve"]["script_evidence"] != quote:
                raise IdempotencyConflict("Script price changed after reservation")
            return
        if (
            call["status"] not in ("pending_dispatch", "dispatching")
            or call["detail"].get("execution_kind")
            not in ("formal_script", "registry_script")
            or call["detail"].get("script_quote") != quote
            or not quote.get("executor_digest")
            or quote.get("payment") not in ("budget", "simulation")
        ):
            raise IdempotencyConflict(
                "Script reservation differs from approved dispatch"
            )
        budget = Budget.model_validate(task["budget"])
        maximum = Decimal(quote["maximum"])
        if (
            not maximum.is_finite()
            or maximum < 0
            or budget.currency != quote["currency"]
        ):
            raise BudgetExhausted("Root budget cannot cover the approved script price")
        (await repo.commission_budget(str(task["id"]))).authorize(budget, maximum)
        await _entry(repo, task, call, "reserve", maximum, quote)
        budget.reserved += maximum
        await repo.cas_task(
            str(task["id"]),
            expected_version=task["state_version"],
            budget=budget.as_json(),
        )


async def settle(
    repo: WorkbenchStore,
    owner: str,
    call_id: str,
    *,
    amount: Decimal,
    evidence: dict[str, Any],
) -> None:
    """A missing receipt keeps its reservation. Duplicate receipts debit once."""
    async with repo.transaction():
        task, call, entries = await _locked(repo, owner, call_id)
        held = entries.get("reserve")
        if (
            held is None
            or not amount.is_finite()
            or not Decimal(0) <= amount <= held["amount"]
        ):
            raise IdempotencyConflict(
                "Script usage exceeds or lacks its approved reservation"
            )
        previous = entries.get("consume")
        if previous is not None:
            if previous["amount"] != amount or previous["script_evidence"] != evidence:
                raise IdempotencyConflict("Conflicting final script usage receipt")
            return
        # A changed price blocks dispatch. If preparation never crossed the
        # launch boundary, release the original hold at its own price.
        quote = (
            held["script_evidence"]
            if "stage" in evidence
            else call["detail"]["script_quote"]
        )
        try:
            verify_proof(
                {"quote": quote, "usage": evidence, "amount": str(amount)},
                call_id,
                quote,
                allow_unstarted=True,
            )
        except (ValueError, CapabilityError) as exc:
            raise IdempotencyConflict(
                "Script usage does not prove the requested charge"
            ) from exc
        budget = _reserved_budget(task, call, entries, quote)
        await _entry(repo, task, call, "consume", amount, evidence)
        if held["amount"] > amount:
            await _entry(repo, task, call, "release", held["amount"] - amount, evidence)
        budget.reserved -= held["amount"]
        budget.used += amount
        await repo.cas_task(
            str(task["id"]),
            expected_version=task["state_version"],
            budget=budget.as_json(),
        )


def verify_proof(
    proof: dict[str, Any] | None,
    call_id: str | UUID,
    quote: dict[str, Any],
    *,
    allow_unstarted: bool = False,
) -> Decimal:
    from app.domain.workbench.execution_receipts import BilledUsage
    from app.domain.workbench.script_pricing import price_record

    if not proof or proof.get("quote") != quote:
        raise ValueError("Approved tariff and metering proof differ")
    usage = proof.get("usage")
    if not isinstance(usage, dict) or "amount" not in proof:
        raise ValueError("Missing script usage or amount")
    if allow_unstarted and "stage" in usage:
        if (
            set(usage) != {"run_id", "stage"}
            or str(usage["run_id"]) != str(call_id)
            or not isinstance(usage["stage"], str)
            or usage["stage"]
            not in {
                "before_provisioning",
                "environment_unavailable_before_creation",
                "slot_occupied_before_creation",
                "isolation_unavailable_before_creation",
                "invalid_execution_before_creation",
                "prepare_connection_not_established",
            }
            or Decimal(proof["amount"]) != 0
        ):
            raise ValueError("Invalid receipt for a script that never started")
        return Decimal(0)
    meter = BilledUsage.model_validate(usage.get("meter"))
    if not allow_unstarted and meter.state == "not_started":
        raise ValueError("A completed delivery requires execution evidence")
    amount, usage = price_record(quote, call_id, meter)
    if proof["usage"] != usage or amount != Decimal(proof["amount"]):
        raise ValueError(
            "Retained script consumption differs from the measured interval"
        )
    return amount


async def cost_proof(
    repo: WorkbenchStore,
    call: dict[str, Any],
    subject: dict[str, Any],
    *,
    allow_unstarted: bool = False,
) -> dict[str, Any]:
    quote = call["detail"]["script_quote"]
    if call["detail"].get("execution_kind") == "formal_script":
        from app.domain.workbench.script_pricing import script_preview_matches

        if not script_preview_matches(subject, call["detail"]):
            raise ValueError("The approved script preview differs from the call")
    if subject.get("script_quote") != quote:
        raise ValueError("Approved price was not shown for this call")
    rows = await repo.script_budget_entries(call["id"])
    if "reserve" not in rows or "consume" not in rows:
        raise ValueError("Script consumption is unresolved")
    hold, charged = rows["reserve"], rows["consume"]
    if any(
        str(r["task_id"]) != str(call["task_id"])
        or str(r["attempt_id"]) != str(call["attempt_id"])
        for r in rows.values()
    ):
        raise ValueError("Script was charged to another task or attempt")
    release = rows.get("release", {}).get("amount", Decimal(0))
    if (
        "release" in rows
        and rows["release"]["script_evidence"] != charged["script_evidence"]
    ):
        raise ValueError("Release and debit have different metering evidence")
    if (
        hold["amount"] != Decimal(quote["maximum"])
        or hold["amount"] != charged["amount"] + release
    ):
        raise ValueError("Script reservation did not settle")
    proof = {
        "quote": hold["script_evidence"],
        "amount": str(charged["amount"]),
        "usage": charged["script_evidence"],
    }
    verify_proof(proof, call["id"], quote, allow_unstarted=allow_unstarted)
    return proof


def case_script_cost(case: dict[str, Any]) -> Decimal:
    # The recursive presenter also lists leaves in steps; count each call once.
    records = [case.get("governance")] + [
        step.get("governance") for step in case.get("steps", [])
    ]
    return sum(
        (
            Decimal(g["script_cost"]["amount"])
            for g in records
            if g and g.get("script_cost")
        ),
        Decimal(0),
    )


async def task_script_cost(repo: WorkbenchStore, task_id: str | UUID) -> Decimal:
    return sum(
        (
            r["amount"]
            for r in await repo.ledger_list(str(task_id))
            if r["entry"] == "consume" and r.get("script_call_id")
        ),
        Decimal(0),
    )
