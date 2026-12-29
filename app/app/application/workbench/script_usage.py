"""Read the original container meter independently of the program's business outcome."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.script_budget import cost_proof, verify_proof
from app.domain.workbench.billing_receipt import verified_receipt
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.execution_receipts import funding_proof, unstarted
from app.domain.workbench.source_tasks import PROGRAM_TASKS, SourceTask


def meter_matches(
    row: dict[str, Any],
    *,
    purpose: Literal["confirmed", "settle", "lookup"] = "confirmed",
) -> bool:
    """A read-only lookup can use the original debit before Billing acknowledges it."""
    try:
        proof = {key: row[key] for key in ("quote", "usage", "amount")}
        tariff = row["tariff"]
        if not row["balanced"] or row["held"] != Decimal(tariff["maximum"]):
            return False
        amount = verify_proof(
            proof, row["id"], tariff, allow_unstarted=row["status"] == "failed"
        )
        before_start = unstarted(row["usage"])
        if tariff["payment"] == "simulation":
            if (
                row["authorization"] != digest([str(row["id"]), row["digest"], tariff])
                or row["proof"] != funding_proof(row["usage"])
                or (not before_start and not row["reservation"])
            ):
                return False
            if purpose in ("settle", "lookup"):
                if before_start or row["funding"] != "settle":
                    return False
            elif (
                row["funding_issue"]
                or row["funding"] != ("released" if before_start else "spent")
                or (not before_start and row["settled"] != amount)
            ):
                return False
        elif (
            purpose == "settle"
            or tariff["payment"] != "budget"
            or row["funding"] is not None
        ):
            return False
        if before_start:
            return purpose == "confirmed" and amount == 0 and row["ref"] is None
        if not row["original"] or row["ref"] != row["id"]:
            return False
        if purpose == "lookup" and row["ack"] is None:
            if row["issue"] not in (None, "awaiting_ack", "check_original"):
                return False
        elif row["issue"] or not verified_receipt(row):
            return False
        fact = row["fact"]
        return bool(
            fact["kind"] == "script"
            and fact["session"] == str(row["session_id"])
            and fact["task"] == str(row["task_id"])
            and fact["attempt"] == str(row["attempt_id"])
            and fact["currency"] == tariff["currency"]
            and fact["terms"] == fact["approved"] == tariff["tariff_digest"]
            and fact["seconds"] == row["usage"]["seconds"]
            and fact["rate"] == tariff["per_container_second"]
            and Decimal(fact["estimate"]) == amount
        )
    except (
        WorkbenchError,
        KeyError,
        ValueError,
        TypeError,
        ArithmeticError,
        AttributeError,
    ):
        return False


async def confirmed_charges(
    repo: WorkbenchStore, owner: str, calls: list[UUID]
) -> dict[UUID, Decimal]:
    """One lookup per visible page, with separate evidence for every call."""
    if not calls:
        return {}
    rows = await repo.script_meters(owner, calls)
    return {row["id"]: row["amount"] for row in rows if meter_matches(row)}


class ScriptUsage(BaseModel):
    """Shared evidence contains no price, private material, or provider identifiers."""

    model_config = ConfigDict(extra="forbid", strict=True)
    stop_requested: bool
    container: Literal["pending", "ended", "not_started"]
    seconds: str | None = Field(pattern=r"^(?:0|[1-9][0-9]?)(?:\.[0-9]{1,6})?$")

    @model_validator(mode="after")
    def validate_seconds(self) -> Self:
        if (self.container == "pending") != (self.seconds is None) or (
            self.container == "not_started" and self.seconds != "0"
        ):
            raise ValueError("Inconsistent container state and duration")
        return self


@dataclass(frozen=True)
class MeterReading:
    usage: ScriptUsage
    debit: Decimal | None


async def _subject(
    repo: WorkbenchStore,
    task: dict[str, Any],
    attempt: dict[str, Any],
    call: dict[str, Any],
) -> dict[str, Any]:
    if task["pack_source"] in PROGRAM_TASKS:
        return {"script_quote": SourceTask.load(task).quote}
    if (
        not call.get("interaction_id")
        or call["detail"]["execution_kind"] != "formal_script"
    ):
        raise ValueError("No approved script action")
    interaction = await repo.get_interaction(
        str(call["interaction_id"]), owner_actor_id=str(task["owner_actor_id"])
    )
    if (
        str(interaction["session_id"]) != str(task["session_id"])
        or str(interaction["task_id"]) != str(task["id"])
        or str(interaction["attempt_id"]) != str(attempt["id"])
        or interaction["kind"] != "tool_approval"
        or interaction["subject_digest"] != call["digest"]
    ):
        raise ValueError("Script approval belongs to another attempt")
    return interaction["prompt"]["subject"]


async def script_reading(
    repo: WorkbenchStore,
    task: dict[str, Any],
    attempt: dict[str, Any],
    call: dict[str, Any] | None,
) -> MeterReading | None:
    """Requires a call checked by operation_evidence for this exact attempt."""
    if (
        not call
        or call["detail"].get("execution_kind")
        not in ("registry_script", "formal_script")
        or call["status"] not in ("dispatching", "unknown", "failed", "succeeded")
    ):
        return None
    result = call["detail"].get("result")
    stop = isinstance(result, dict) and result.get("stop_requested") is True
    try:
        subject = await _subject(repo, task, attempt, call)
        proof = await cost_proof(
            repo, call, subject, allow_unstarted=call["status"] in ("failed", "unknown")
        )
        if proof["quote"]["currency"] != task["budget"]["currency"]:
            raise ValueError("Script meter and task currencies differ")
        evidence = proof["usage"]
        started = not unstarted(evidence)
        usage = ScriptUsage(
            stop_requested=stop,
            container="ended" if started else "not_started",
            seconds=evidence["seconds"] if started else "0",
        )
        return MeterReading(usage, Decimal(proof["amount"]))
    except (
        WorkbenchError,
        ValueError,
        ArithmeticError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return MeterReading(
            ScriptUsage(stop_requested=stop, container="pending", seconds=None), None
        )
