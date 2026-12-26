"""Program trial estimates from original usage, never from the test verdict."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.script_usage import confirmed_charges
from app.domain.billing_usage import Amount
from app.domain.workbench.billing_receipt import verified_receipt
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.formal_method_execution_generated import (
    FormalMethodExecutionRequest,
    ProgramCharges,
    fingerprint,
)

_amount = TypeAdapter(Amount)


def _metered(
    rows: Sequence[dict[str, Any]], *, extraction: bool, charges: dict[UUID, Decimal]
) -> tuple[Decimal, Decimal, bool]:
    program = model = Decimal(0)
    pending = False
    seen = set()
    for row in rows:
        if row["outstanding"]:
            pending = True
        ref = row["ref"]
        if ref is None:
            continue
        fact = row["fact"]
        if (
            ref in seen
            or not row["attempt"]
            or fact["task"] != row["task"]
            or fact["attempt"] != row["attempt"]
            or fact["currency"] != "CNY"
        ):
            raise ValueError("Unrelated or repeated metering record")
        seen.add(ref)
        amount = Decimal(_amount.validate_python(fact["estimate"]))
        if fact["kind"] == "script":
            if str(ref) != row["call_id"] or fact["terms"] != fact["approved"]:
                raise ValueError("Another program or tariff")
            program += amount
            if row["live"] and charges.get(ref) != amount:
                pending = True
            if row["settled"] is not None and row["settled"] != amount:
                pending = True
        elif fact["kind"] == "conversation" and extraction:
            model += amount
        else:
            raise ValueError("Unexpected usage for a direct program")
        if (
            row["issue"]
            or not verified_receipt(row)
            or row["ack"]["nature"] == "unverified"
        ):
            pending = True
    return program, model, pending


async def trial_charges(
    repo: WorkbenchStore,
    owner: str,
    request: FormalMethodExecutionRequest,
    state: str | None,
    admission: dict[str, Any],
    cases: Sequence[dict[str, Any]],
    spent: Decimal,
) -> ProgramCharges | None:
    source = request.draft.source
    if (
        state not in {"passed", "failed", "cancelled"}
        or not source
        or source.kind != "registered_script"
    ):
        return None
    extraction = bool(request.execution.model_probe)
    if not any(c.get("program_trace") for c in cases) and not (
        extraction and any(c.get("attempt_id") for c in cases)
    ):
        return None
    run_id = str(request.run_id)
    rows = await repo.program_trial_usage(owner, run_id)
    try:
        charges = await confirmed_charges(
            repo,
            owner,
            [
                row["ref"]
                for row in rows
                if row["live"] and row["ref"] and row["fact"]["kind"] == "script"
            ],
        )
        program, model, pending = _metered(rows, extraction=extraction, charges=charges)
        matches = program + model == spent
    except (ArithmeticError, KeyError, TypeError, ValueError):
        matches = False
        program = model = Decimal(0)
        pending = True
    if state == "passed":
        # Only an admitted result has a signed-off execution digest. Later
        # acknowledgements can affect billing status, never those sealed amounts.
        record = await repo.formal_validation(owner, run_id)
        evidence = (record or {}).get("execution_evidence")
        receipt = (admission.get("receipt") or {}).get("execution") or {}
        if not evidence or fingerprint(evidence) != receipt.get("evidence_digest"):
            raise CapabilityError("Program charges have no matching sealed execution")
        sealed = Decimal(evidence["script_cost"]), Decimal(evidence["model_cost"])
        pending = pending or not matches or sealed != (program, model)
        program, model = sealed
    elif not matches or (pending and not spent):
        return ProgramCharges(program=None, model=None, pending=True)
    return ProgramCharges(
        program=format(program, "f"), model=format(model, "f"), pending=pending
    )
