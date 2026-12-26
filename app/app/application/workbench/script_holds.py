"""Only a verified original hold can release a waiting dispatch to its normal checks."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Protocol

from app.application.errors.exceptions import ServiceUnavailableError
from app.application.workbench.script_usage import meter_matches
from app.domain.script_holds import HoldAction, HoldReceipt, ScriptHold


class HoldQueue(Protocol):
    async def claim(self) -> dict[str, Any] | None: ...
    async def finish(
        self,
        row: dict[str, Any],
        state: str,
        issue: str | None,
        reply: HoldReceipt | None,
    ) -> None: ...


class HoldClient(Protocol):
    async def send(self, cmd: HoldAction) -> HoldReceipt: ...


async def reconcile(queue: HoldQueue, client: HoldClient) -> bool:
    row = await queue.claim()
    if not row:
        return False
    stage = row["state"]
    state = stage
    issue = "check_original"
    ack = None
    try:
        request = ScriptHold.model_validate(row["request"])
        proof = row["proof"]
        if stage == "settle":
            meter = row["meter"]
            if (
                not meter
                or meter["id"] != request.reference
                or not meter_matches(meter, purpose="settle")
            ):
                raise ValueError("Settlement has no matching script meter")
            proof = meter["ack"]["evidence"]

        async def ask(action: str) -> HoldReceipt:
            command = HoldAction.model_validate(
                dict(
                    request=request,
                    action=action,
                    reservation=row["reservation"]
                    if action in ("settle", "uncertain")
                    else None,
                    proof=proof if action not in ("lookup", "reserve") else None,
                )
            )
            answer = await client.send(command)
            if (
                answer.reference != request.reference
                or answer.authorization != request.authorization
            ):
                raise ValueError("Unrelated response")
            if (
                row["reservation"] is not None
                and answer.reservation != row["reservation"]
            ):
                raise ValueError("Another reservation")
            return answer

        expected = dict(
            pending="held", settle="spent", not_started="released", uncertain="unknown"
        )[stage]
        reply = await ask("lookup") if row["checks"] > 1 else None
        if reply is None or reply.state != expected:
            if reply and reply.state in ("released", "spent"):
                raise ValueError("Terminal outcome differs")
            reply = await ask("reserve" if stage == "pending" else stage)
        if reply.state == "blocked":
            issue = reply.issue
        elif reply.state == expected:
            if stage == "settle" and (
                reply.amount is None or Decimal(reply.amount) != row["meter"]["amount"]
            ):
                raise ValueError("Settlement differs from the measured cost")
            state, issue, ack = reply.state, None, reply
        elif stage == "settle" and reply.state == "unknown":
            state, issue, ack = "unknown", None, reply
    except (ServiceUnavailableError, OSError, ValueError, ArithmeticError):
        # A timeout, including during lookup, never permits a new execution.
        issue = "check_original"
    except Exception as exc:
        logging.getLogger(__name__).error(
            "Script hold reconciliation fault (%s)", type(exc).__name__
        )
        issue = "check_original"
    await queue.finish(row, state, issue, ack)
    return True
