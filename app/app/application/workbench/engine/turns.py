"""Turn delivery, synchronous association and same-turn controls."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.application.ports.workbench import AppServerConnection
from app.application.workbench.engine.policy import TurnAccess
from app.domain.workbench.native_target import target_agrees


@dataclass(frozen=True)
class Submission:
    text: str
    access: TurnAccess
    inputs: list[dict[str, Any]]
    request_id: str | None = None


def start_receipt(result: object, thread_id: str) -> dict[str, Any] | None:
    if (
        not isinstance(result, dict)
        or not target_agrees(result, thread_id=thread_id)
        or result.get("threadId", thread_id) != thread_id
    ):
        return None
    turn = result.get("turn")
    if not isinstance(turn, dict) or turn.get("threadId", thread_id) != thread_id:
        return None
    tid = turn.get("id")
    if (
        not isinstance(tid, str)
        or not tid.strip()
        or len(tid) > 128
        or result.get("turnId", tid) != tid
    ):
        return None
    return turn


async def submit(
    client: AppServerConnection,
    thread_id: str,
    message: Submission,
    associate: Callable[[str], None],
) -> dict[str, Any] | None:
    # Only the frame reader may bind a turn. Never infer it from the next
    # notification, or register it on the caller's later coroutine wakeup.
    if not thread_id or not thread_id.strip():
        raise ValueError("An exact target is required")
    receipt = None
    observed = False

    def observe(result: object) -> None:
        nonlocal receipt, observed
        if observed:
            raise RuntimeError("Duplicate start reply")
        observed = True
        receipt = start_receipt(result, thread_id)
        if receipt is not None:
            associate(receipt["id"])

    params = {
        "threadId": thread_id,
        "input": [*message.inputs, {"type": "text", "text": message.text}],
        **message.access.parameters(),
    }
    if message.request_id is not None:
        params["clientUserMessageId"] = message.request_id
    await client.request("turn/start", params, timeout=120, on_result=observe)
    return receipt


async def interrupt(client: AppServerConnection, thread: str, turn: str) -> None:
    if not thread or not turn:
        raise ValueError("An exact target is required")
    await client.request(
        "turn/interrupt", {"threadId": thread, "turnId": turn}, timeout=30
    )


async def steer(client: AppServerConnection, thread: str, turn: str, text: str) -> None:
    if not thread or not turn:
        raise ValueError("An exact target is required")
    await client.request(
        "turn/steer",
        {
            "threadId": thread,
            "expectedTurnId": turn,
            "input": [{"type": "text", "text": text}],
        },
        timeout=30,
    )
