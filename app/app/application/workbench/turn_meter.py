"""Reconcile a closed model attempt. Estimates retain the original reservation."""

from decimal import Decimal

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.turn import TurnResult
from app.domain.workbench.errors import IdempotencyConflict
from app.domain.workbench.models import Budget
from app.domain.workbench.states import ATTEMPT_TERMINAL


class TurnMeter:
    def __init__(self, repo: WorkbenchStore) -> None:
        self.repo = repo

    async def receive(self, task_id: str, attempt_id: str, result: TurnResult) -> None:
        """Only the originating driver can bind a response racing with cancellation."""
        async with self.repo.transaction():
            await self.repo.get_task(task_id, for_update=True)
            attempt = await self.repo.get_attempt(attempt_id, for_update=True)
            if (
                str(attempt["task_id"]) != task_id
                or attempt["status"] not in ATTEMPT_TERMINAL
            ):
                raise IdempotencyConflict("Wrong closed attempt for driver response")
            refs = attempt.get("refs") or {}
            pending = refs.get("usage_pending")
            final = result.not_started or (
                result.usage_final and result.cost is not None
            )
            if pending and result.turn_id and (not final or not pending.get("turn_id")):
                if (
                    not pending.get("turn_id")
                    and "native_dispatch_revision" not in refs
                    and not refs.get("formal_model_probe")
                ):
                    raise IdempotencyConflict("Missing original turn admission")
                await self.observe_pending_usage(
                    task_id,
                    attempt_id=attempt_id,
                    turn_id=result.turn_id,
                    estimated_cost=None if final else result.cost,
                    tokens=result.tokens,
                )
            if final:
                await self.record_late_cost(
                    task_id,
                    attempt_id=attempt_id,
                    turn_id=result.turn_id,
                    consumed=result.cost if result.cost is not None else Decimal("0"),
                    tokens=result.tokens,
                    not_started=result.not_started,
                )

    async def observe_pending_usage(
        self,
        task_id: str,
        *,
        attempt_id: str,
        turn_id: str,
        estimated_cost: Decimal | None,
        tokens: dict | None,
    ) -> None:
        """A trusted driver reports partial usage after cancellation, not a final bill."""
        if not turn_id or (
            estimated_cost is not None
            and (not estimated_cost.is_finite() or estimated_cost < 0)
        ):
            raise ValueError(
                "Pending usage requires a turn and nonnegative reported cost"
            )
        async with self.repo.transaction():
            task = await self.repo.get_task(task_id, for_update=True)
            attempt = await self.repo.get_attempt(attempt_id, for_update=True)
            if str(attempt["task_id"]) != task_id:
                raise IdempotencyConflict(
                    "Pending usage attempt belongs to another task"
                )
            refs = dict(attempt.get("refs") or {})
            if refs.get("instruction_quote"):
                raise IdempotencyConflict(
                    "Instruction metering requires its final provider receipt"
                )
            pending = refs.get("usage_pending")
            if not pending:
                return
            if any(
                value is not None and value != turn_id
                for value in (pending.get("turn_id"), refs.get("runtime_turn_id"))
            ):
                raise IdempotencyConflict("Pending usage belongs to another turn")
            held = Decimal(str(pending["reserved"]))
            wanted = max(held, estimated_cost or Decimal("0"))
            observed = {
                "turn_id": turn_id,
                "estimated_cost": str(estimated_cost)
                if estimated_cost is not None
                else None,
                "tokens": tokens or {},
                "complete": False,
            }
            if (
                observed == refs.get("usage_observed")
                and wanted == held
                and pending.get("turn_id") == turn_id
            ):
                return
            refs["runtime_turn_id"] = turn_id
            refs["usage_observed"] = observed
            refs["usage_pending"] = {
                **pending,
                "turn_id": turn_id,
                "reserved": str(wanted),
                "reported_cost": observed["estimated_cost"],
            }
            await self.repo.update_attempt(attempt_id, refs=refs)
            budget = Budget.model_validate(task["budget"])
            if wanted > held:
                budget.reserved += wanted - held
                await self.repo.ledger_append(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    entry="reserve",
                    amount=wanted - held,
                    note="late partial usage awaiting final reconciliation",
                )
                await self.repo.settle_task_budget(
                    task_id,
                    expected_version=int(task["state_version"]),
                    budget=budget.as_json(),
                )
            await self.repo.append_event(
                session_id=str(task["session_id"]),
                kind="task",
                event_type="attempt/usage_pending",
                payload={
                    "attempt_id": attempt_id,
                    "turn_id": turn_id,
                    "reported_cost": observed["estimated_cost"],
                    "complete": False,
                },
                task_id=task_id,
                attempt_id=attempt_id,
            )

    async def record_late_cost(
        self,
        task_id: str,
        *,
        attempt_id: str,
        consumed: Decimal,
        tokens: dict | None,
        turn_id: str | None,
        not_started: bool = False,
    ) -> None:
        """Settle the original pending turn once, without reopening the business task."""
        if not consumed.is_finite() or consumed < 0:
            raise ValueError("Invalid consumption")
        if not_started and (
            consumed != 0 or turn_id is not None or any((tokens or {}).values())
        ):
            raise ValueError("An unstarted turn cannot have usage or an identity")
        async with self.repo.transaction():
            task = await self.repo.get_task(task_id, for_update=True)
            attempt = await self.repo.get_attempt(attempt_id, for_update=True)
            if str(attempt["task_id"]) != task_id:
                raise IdempotencyConflict("late cost attempt belongs to another task")
            refs = attempt.get("refs") or {}
            if refs.get("instruction_quote"):
                bill = refs.get("instruction_usage")
                if (
                    not bill
                    or not_started
                    or turn_id != bill["turn_id"]
                    or consumed != Decimal(bill["amount"])
                    or tokens != bill["tokens"]
                    or attempt["status"] not in ATTEMPT_TERMINAL
                ):
                    raise IdempotencyConflict(
                        "Instruction cost requires its final provider receipt"
                    )
            if attempt["status"] not in ATTEMPT_TERMINAL:
                raise IdempotencyConflict("Live usage requires the original transition")
            pending = refs.get("usage_pending")
            if not pending:
                settled = refs.get("usage_reconciled") or {}
                if (
                    not_started
                    and not attempt.get("turn_ids")
                    and not refs.get("runtime_turn_id")
                    and (
                        settled.get("not_started")
                        or not settled
                        and "native_dispatch_revision" not in refs
                    )
                ):
                    return
                if turn_id and turn_id in (attempt.get("turn_ids") or []):
                    receipts = [
                        entry
                        for entry in await self.repo.ledger_list(task_id)
                        if str(entry["attempt_id"]) == attempt_id
                        and entry["entry"] == "consume"
                        and entry["model_turn_id"] == turn_id
                    ]
                    if (
                        len(receipts) == 1
                        and receipts[0]["amount"] == consumed
                        and receipts[0]["tokens"] == (tokens or {})
                    ):
                        return
                raise IdempotencyConflict(
                    "No matching outstanding usage or identical final receipt"
                )
            if (
                (not not_started and not turn_id)
                or pending.get("turn_id") != turn_id
                or refs.get("runtime_turn_id") not in (None, turn_id)
            ):
                raise IdempotencyConflict(
                    "Pending usage requires its exact recorded turn"
                )
            held = Decimal(str(pending["reserved"]))
            refs.pop("usage_pending")
            refs["usage_reconciled"] = {"turn_id": turn_id, "amount": str(consumed)}
            if not_started:
                refs["usage_reconciled"]["not_started"] = True
            await self.repo.update_attempt(
                attempt_id,
                budget_consumed={
                    "amount": str(
                        Decimal(str(attempt["budget_consumed"].get("amount", "0")))
                        + consumed
                    ),
                    "tokens": tokens or {},
                },
                **({"turn_ids": [*attempt["turn_ids"], turn_id]} if turn_id else {}),
                refs=refs,
            )
            budget = Budget.model_validate(task["budget"])
            budget.used += consumed
            if held:
                if held < 0 or held > budget.reserved:
                    raise IdempotencyConflict(
                        "Pending usage reservation is inconsistent"
                    )
                budget.reserved -= held
                await self.repo.ledger_append(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    entry="release",
                    amount=held,
                    note="pending usage reconciled",
                )
            await self.repo.settle_task_budget(
                task_id,
                expected_version=int(task["state_version"]),
                budget=budget.as_json(),
            )
            test_run = await self.repo.test_run_for_task(task_id)
            if test_run is not None:
                await self.repo.reconcile_test_run_spent(test_run["run_id"])
            await self.repo.ledger_append(
                task_id=task_id,
                attempt_id=attempt_id,
                entry="consume",
                amount=consumed,
                model_turn_id=turn_id,
                tokens=tokens or {},
            )
            await self.repo.append_event(
                session_id=str(task["session_id"]),
                kind="task",
                event_type="attempt/late_cost",
                payload={
                    "attempt_id": attempt_id,
                    "consumed": str(consumed),
                    "turn_id": turn_id,
                },
                task_id=task_id,
                attempt_id=attempt_id,
            )
