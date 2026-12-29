"""Decide whether the unpaid part of each original action is actually bounded."""

import re
from collections import defaultdict
from decimal import Decimal
from typing import Any

from app.domain.script_holds import ScriptHold
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.instruction_requests import InstructionRoute, quoted_prices
from app.domain.workbench.script_pricing import SCRIPT_MAXIMUM_SECONDS


def _model(row: dict[str, Any]) -> bool:
    quote, claim, pending = row["quote"], row["claim"], row["pending"]
    if not all(isinstance(obj, dict) for obj in (quote, claim, pending)):
        return False
    if not isinstance(quote.get("base_url"), str):
        return False
    route = InstructionRoute(
        row["provider"],
        row["model"],
        quote["base_url"],
        quote["context_tokens"],
        quote["output_tokens"],
    )
    expected = route.quote(quoted_prices([quote]))
    limit = claim["output_tokens"]
    return (
        all(quote.get(k) == v for k, v in expected.items())
        and quote["currency"] == row["currency"]
        and bool(claim["turn_id"])
        and claim["turn_id"] == pending["turn_id"] == row["turn_id"]
        and type(limit) is int
        and 0 < limit <= route.output_tokens
        and re.fullmatch("[0-9a-f]{64}", claim["digest"]) is not None
        and Decimal(pending["reserved"]) == row["amount"] == Decimal(quote["maximum"])
        and row["intact"]
        and not pending.get("reported_cost")
    )


def _script(row: dict[str, Any]) -> bool:
    q = row["quote"]
    if not isinstance(q, dict) or not row["intact"] or q != row["claim"]:
        return False
    rate = Decimal(q["per_container_second"])
    if not (
        rate.is_finite()
        and rate >= 0
        and q["currency"] == row["currency"] == "CNY"
        and q["maximum_seconds"] == SCRIPT_MAXIMUM_SECONDS
        and rate * SCRIPT_MAXIMUM_SECONDS == Decimal(q["maximum"]) == row["amount"]
        and q["evidence_reference"]
        and re.fullmatch(r"sha256:[0-9a-f]{64}", q["evidence_digest"])
        and re.fullmatch("[0-9a-f]{64}", q["tariff_digest"])
    ):
        return False
    if q["payment"] == "budget":
        return row["funding"] is None
    if (
        q["payment"] != "simulation"
        or row["funding"] != "held"
        or not row["reservation"]
    ):
        return False
    hold = ScriptHold.model_validate(row["request"])
    return (
        hold.reference == row["reference"]
        and hold.task == row["task_id"]
        and hold.attempt == row["attempt_id"]
        and hold.work == row["root_id"]
        and hold.currency == q["currency"]
        and Decimal(hold.maximum) == row["amount"]
        and Decimal(hold.rate) == rate
        and hold.tariff == q["tariff_digest"]
        and hold.authorization == digest([str(hold.reference), row["digest"], q])
    )


def coverage(rows: list[dict[str, Any]]) -> bool:
    """No task may borrow a sibling's hold or reuse an active attempt's allocation."""
    totals: dict[Any, Decimal] = defaultdict(Decimal)
    for row in rows:
        try:
            if not (_model(row) if row["kind"] == "model" else _script(row)):
                return False
            totals[row["task_id"]] += row["amount"]
            if totals[row["task_id"]] > row["held"] - row["active"]:
                return False
        except (KeyError, TypeError, ArithmeticError, ValueError, CapabilityError):
            return False
    return True
