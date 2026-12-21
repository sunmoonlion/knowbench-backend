"""Only a verified original hold can release a waiting dispatch to its normal checks."""

from decimal import Decimal

from app.application.workbench.script_usage import meter_matches
from app.domain.script_holds import HoldAction, ScriptHold


async def reconcile(queue, client):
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

        async def ask(action):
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
            if stage == "settle" and Decimal(reply.amount) != row["meter"]["amount"]:
                raise ValueError("Settlement differs from the measured cost")
            state, issue, ack = reply.state, None, reply
        elif stage == "settle" and reply.state == "unknown":
            state, issue, ack = "unknown", None, reply
    except Exception:
        # A timeout, including during lookup, never permits a new execution.
        issue = "check_original"
    await queue.finish(row, state, issue, ack)
    return True
