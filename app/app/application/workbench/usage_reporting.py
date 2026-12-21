"""Pass receipts to Billing without authority to issue work or debit an account."""

import asyncio
import logging
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError

from app.domain.billing_usage import Quantities, UsageAck, UsageRecord
from app.domain.workbench.capabilities import digest

logger = logging.getLogger(__name__)


class BillingReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: UUID
    currency: Literal["CNY", "USD"]
    kind: Literal["conversation", "instruction", "script"]
    occurred: AwareDatetime


def verified_receipt(row: dict) -> BillingReceipt | None:
    try:
        ack = UsageAck.model_validate(row["ack"])
        fact = row["fact"]
        if ack.reference != row["ref"] or ack.evidence != digest(
            [fact["kind"], str(row["ref"]), fact["stream"]]
        ):
            return None
        if fact["kind"] == "script" and (
            ack.nature != "runtime_estimate"
            or ack.amount is None
            or Decimal(ack.amount) != Decimal(fact["estimate"])
        ):
            return None
        return BillingReceipt(
            reference=ack.reference,
            currency=fact["currency"],
            kind=fact["kind"],
            occurred=row["occurred"],
        )
    except (KeyError, ValidationError, ArithmeticError, TypeError):
        return None


def measured(raw):
    parts = Quantities.model_validate({k: raw[k] for k in Quantities.model_fields})
    if sum(parts.model_dump().values()) != raw["total"]:
        raise ValueError("Token total differs")
    return parts


def money(raw):
    return None if raw is None else format(Decimal(raw), "f")


def project(row) -> UsageRecord:
    f = row["fact"]
    common = {
        k: f.get(k)
        for k in (
            "project",
            "session",
            "task",
            "work",
            "attempt",
            "role",
            "step",
            "agent",
            "currency",
            "source",
        )
    }
    if f["kind"] == "script":
        if f["terms"] != f["approved"]:
            raise ValueError("Script tariff differs")
        meter = dict(
            kind="script",
            seconds=money(f["seconds"]),
            rate=money(f["rate"]),
            terms=f["terms"].removeprefix("sha256:"),
            estimate=money(f["estimate"]),
        )
    else:
        try:
            tariff = UUID(f["price"]) if f["price"] else None
        except ValueError:
            # Historical manual price labels are not billing version IDs.
            tariff = None
        meter = dict(
            kind=f["kind"],
            provider=f["provider"] or None,
            model=f["model"] or None,
            connection=f.get("connection"),
            tariff=tariff,
            units=measured(f["units"]),
            cumulative=measured(f["cumulative"]),
            estimate=money(f["estimate"]),
        )
    return UsageRecord.model_validate(
        dict(
            **common,
            reference=row["ref"],
            subject=row["subject"],
            issuer=row["issuer"],
            occurred=row["occurred"],
            turn=f["stream"],
            evidence=digest([f["kind"], str(row["ref"]), f["stream"]]),
            meter=meter,
        )
    )


async def deliver(queue, client) -> bool:
    row = await queue.claim()
    if not row:
        return False
    issue = "invalid_evidence"
    ack = None
    try:
        record = project(row)
        issue = "check_original"
        result = await client.send(record, lookup=True) if row["attempts"] > 1 else None
        if result is None:
            result = await client.send(record, lookup=False)
        if not result or not verified_receipt({**row, "ack": result}):
            raise ValueError("Unrelated usage receipt")
        ack = result
    except Exception:
        # Do not expose validation inputs, user identities or remote response bodies.
        logger.warning(
            "Usage receipt %s requires reconciliation: %s", row["ref"], issue
        )
    await queue.finish(row, ack, None if ack else issue)
    return True


async def poll(queue, client, stopping, deliver):
    while not stopping.is_set():
        try:
            if await deliver(queue, client):
                continue
        except Exception:
            logger.warning("Billing acknowledgement unavailable")
        try:
            await asyncio.wait_for(stopping.wait(), 5)
        except TimeoutError:
            pass
