"""Pass receipts to Billing without authority to issue work or debit an account."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from decimal import Decimal, DecimalException
from typing import Any, Protocol
from uuid import UUID

from app.application.errors.exceptions import BadGatewayError, ServiceUnavailableError
from app.domain.billing_usage import Quantities, UsageAck, UsageRecord
from app.domain.workbench.billing_receipt import verified_receipt
from app.domain.workbench.capabilities import digest


class UsageQueue(Protocol):
    async def claim(self) -> dict[str, Any] | None: ...
    async def finish(
        self, row: dict[str, Any], ack: UsageAck | None, issue: str | None
    ) -> None: ...


class UsageClient(Protocol):
    async def send(self, record: UsageRecord, *, lookup: bool) -> UsageAck | None: ...


logger = logging.getLogger(__name__)


def measured(raw: Mapping[str, int]) -> Quantities:
    parts = Quantities.model_validate({k: raw[k] for k in Quantities.model_fields})
    if sum(parts.model_dump().values()) != raw["total"]:
        raise ValueError("Token total differs")
    return parts


def money(raw: Decimal | str | int | None) -> str | None:
    return None if raw is None else format(Decimal(raw), "f")


def project(row: dict[str, Any]) -> UsageRecord:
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


async def deliver(queue: UsageQueue, client: UsageClient) -> bool:
    row = await queue.claim()
    if not row:
        return False
    try:
        record = project(row)
    except (KeyError, TypeError, ValueError, DecimalException):
        logger.warning("Usage receipt %s has invalid evidence", row["ref"])
        await queue.finish(row, None, "invalid_evidence")
        return True

    try:
        result = await client.send(record, lookup=True) if row["attempts"] > 1 else None
        if result is None:
            result = await client.send(record, lookup=False)
        if not result or not verified_receipt({**row, "ack": result}):
            raise ValueError("Unrelated usage receipt")
    except (ValueError, OSError, ServiceUnavailableError, BadGatewayError):
        # Never log validation inputs or remote response bodies.
        logger.warning("Usage receipt %s requires reconciliation", row["ref"])
        await queue.finish(row, None, "check_original")
    else:
        await queue.finish(row, result, None)
    return True


async def poll[Queue, Client](
    queue: Queue,
    client: Client,
    stopping: asyncio.Event,
    deliver: Callable[[Queue, Client], Awaitable[bool]],
) -> None:
    while not stopping.is_set():
        try:
            if await deliver(queue, client):
                continue
        except Exception as exc:
            # Isolate failures of both independent queues. A leased row is
            # reconciled by its original reference after the lease expires.
            logger.warning(
                "Billing acknowledgement unavailable (%s)", type(exc).__name__
            )
        try:
            await asyncio.wait_for(stopping.wait(), 5)
        except TimeoutError:
            pass
