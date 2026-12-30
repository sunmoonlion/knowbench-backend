"""One isolated Codex turn. Only the dedicated worker connection carries model input."""

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Protocol

from app.application.ports.workbench import (
    AppServerConnection,
    NotificationHandler,
    ServerRequestHandler,
)
from app.application.workbench.engine.turns import start_receipt
from app.application.workbench.turn import merge_turn_messages
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.formal_method_execution_generated import bounded_json
from app.domain.workbench.formal_model import PROBE_PASSIVE_ITEMS
from app.domain.workbench.instruction_requests import instruction_guidance
from app.domain.workbench.native_target import (
    target_agrees,
    thread_agrees,
    thread_route_agrees,
)
from app.domain.workbench.script_io import unique_output_object


class InstructionConnector(Protocol):
    def __call__(
        self,
        address: str,
        token: str,
        /,
        *,
        on_notification: NotificationHandler,
        on_server_request: ServerRequestHandler,
        history_only: bool = False,
    ) -> AppServerConnection: ...


class InstructionOutputError(CapabilityError):
    """A stable error code suitable for receipts that must omit private model text."""


def instruction_output(parts: Sequence[object]) -> dict[str, Any]:
    if not parts:
        raise InstructionOutputError("instruction_final_missing")
    text: list[str] = []
    for part in parts:
        if not isinstance(part, str):
            raise InstructionOutputError("instruction_final_invalid")
        text.append(part)
    try:
        result = json.loads("".join(text), object_pairs_hook=unique_output_object)
        bounded_json(result)
    except (ValueError, RecursionError):
        raise InstructionOutputError("instruction_final_invalid_json") from None
    if not isinstance(result, dict):
        raise InstructionOutputError("instruction_output_not_object")
    return result


def _final(item: dict[str, Any]) -> bool:
    return item.get("type") == "agentMessage" and item.get("phase") in (
        None,
        "final_answer",
    )


def _passive(item: dict[str, Any]) -> bool:
    if item.get("type") not in PROBE_PASSIVE_ITEMS:
        return False
    return item.get("type") != "agentMessage" or item.get("phase") in (
        None,
        "commentary",
        "partial_answer",
        "final_answer",
    )


def _completed(turn: dict[str, Any], turn_id: str) -> bool:
    return (
        turn.get("id") == turn_id
        and turn.get("rootTurnId", turn_id) == turn_id
        and turn.get("status") == "completed"
        and turn.get("error") is None
        and all(_passive(item) for item in turn.get("items") or [])
    )


async def run_instruction_turn(
    connector: InstructionConnector,
    worker: dict[str, Any],
    model: str,
    job: dict[str, Any],
    *,
    take_thread: Callable[[str], Awaitable[bool]],
    bind_turn: Callable[[str], Awaitable[None]],
    reject: Callable[[str], Awaitable[None]],
) -> dict[str, Any] | None:
    completed = asyncio.Event()
    thread_id: str | None = None
    turn_id: str | None = None
    messages: list[dict[str, Any]] = []
    failed = False

    def observe_turn(reply: object) -> None:
        nonlocal turn_id
        if not thread_id or turn_id is not None:
            raise CapabilityError("Unexpected instruction turn identity")
        receipt = start_receipt(reply, thread_id)
        if receipt is None:
            raise CapabilityError("Instruction turn target changed")
        turn_id = receipt["id"]

    async def notice(method: str, params: dict[str, Any]) -> None:
        nonlocal failed
        if not thread_id or params.get("threadId") != thread_id or not turn_id:
            return
        if target_agrees(params, thread_id=thread_id, turn_id=turn_id):
            if method == "turn/completed":
                turn = params.get("turn")
                if isinstance(turn, dict) and _completed(turn, turn_id):
                    messages[:] = merge_turn_messages(messages, turn.get("items") or [])
                    completed.set()
                    return
            elif method in ("item/started", "item/completed"):
                item = params.get("item")
                if (
                    params.get("turnId") == turn_id
                    and isinstance(item, dict)
                    and _passive(item)
                ):
                    if method == "item/completed" and _final(item):
                        messages.append(item)
                    return
            else:
                return
        if not failed:
            failed = True
            completed.set()
            await reject(thread_id)

    async def deny(rid: object, method: str, params: dict[str, Any]) -> None:
        nonlocal failed
        failed = True
        try:
            if thread_id is not None:
                await reject(thread_id)
        finally:
            await client.respond_error(rid, -32601, "Instruction tools are disabled")

    client: AppServerConnection = connector(
        worker["ip"],
        worker["app_server_token"],
        on_notification=notice,
        on_server_request=deny,
    )
    try:
        await client.connect()
        opened = await client.request(
            "thread/start",
            {
                "cwd": "/tmp",
                "ephemeral": False,  # Keep history only in the dedicated Pod's temporary volume.
                "sandbox": "read-only",
                "approvalPolicy": "never",
                "dynamicTools": [],
                "environments": [],
                "selectedCapabilityRoots": [],
                "model": model,
                "modelProvider": "instruction",
                "allowProviderModelFallback": False,
                "baseInstructions": instruction_guidance(job),
            },
        )
        if (
            not isinstance(opened, dict)
            or not isinstance(opened.get("thread"), dict)
            or not isinstance(opened.get("sandbox"), dict)
        ):
            raise CapabilityError("Incomplete instruction worker profile")
        thread_id = opened["thread"].get("id")
        if (
            not isinstance(thread_id, str)
            or not 0 < len(thread_id) <= 128
            or not thread_agrees(opened, thread_id)
            or not thread_route_agrees(
                opened, provider="instruction", initial_model=model
            )
            or opened["thread"].get("turns") != []
            or opened["thread"].get("cwd") != "/tmp"
            or opened["thread"].get("ephemeral") is not False
            or opened["sandbox"].get("networkAccess", False) is not False
            or opened.get("approvalPolicy") != "never"
            or opened.get("cwd") != "/tmp"
            or opened.get("sandbox", {}).get("type") != "readOnly"
        ):
            raise CapabilityError(
                "Worker did not open the authorized instruction profile"
            )
        if failed:
            raise CapabilityError("Unexpected instruction worker activity")
        if not await take_thread(thread_id):
            return None
        await client.request(
            "turn/start",
            {
                "threadId": thread_id,
                "environments": [],
                "input": [
                    {
                        "type": "text",
                        "text": json.dumps(job["input"], ensure_ascii=False),
                    }
                ],
                "outputSchema": job["output_schema"],
            },
            on_result=observe_turn,
        )
        if failed:
            raise CapabilityError("Unexpected instruction worker activity")
        if turn_id is None:
            raise CapabilityError("Instruction turn identity is missing")
        await bind_turn(turn_id)
        await asyncio.wait_for(completed.wait(), timeout=180)
        if failed:
            raise InstructionOutputError("instruction_turn_rejected")
        return instruction_output(
            [item.get("text") for item in messages if _final(item)]
        )
    finally:
        await client.close()


async def read_instruction_turn(
    connector: InstructionConnector,
    worker: dict[str, Any],
    thread_id: str,
    turn_id: str,
) -> dict[str, Any] | None:
    """Recover the single recorded turn from this worker without resuming a thread."""

    async def ignore(method: str, params: dict[str, Any]) -> None:
        pass

    async def deny(rid: object, method: str, params: dict[str, Any]) -> None:
        await client.respond_error(rid, -32601, "Read-only instruction recovery")

    client: AppServerConnection = connector(
        worker["ip"],
        worker["app_server_token"],
        on_notification=ignore,
        history_only=True,
        on_server_request=deny,
    )
    try:
        await client.connect()
        page = await client.request(
            "thread/turns/list",
            {"threadId": thread_id, "limit": 2, "itemsView": "full"},
            timeout=10,
        )
        if not target_agrees(page, thread_id=thread_id, turn_id=turn_id):
            raise CapabilityError("Instruction history target changed")
        turns = page.get("data")
        if turns == [] and not page.get("nextCursor"):
            return None
        if (
            not isinstance(turns, list)
            or len(turns) != 1
            or page.get("nextCursor")
            or not isinstance(turns[0], dict)
            or turns[0].get("id") != turn_id
            or not target_agrees(
                {"turn": turns[0]}, thread_id=thread_id, turn_id=turn_id
            )
        ):
            raise CapabilityError("Instruction history has another turn")
        turn = turns[0]
        if turn.get("status") == "inProgress":
            return None
        items = turn.get("items") or []
        if turn.get("itemsView") != "full" or not _completed(turn, turn_id):
            raise CapabilityError(
                "Instruction history has no admissible completed result"
            )
        return instruction_output([item.get("text") for item in items if _final(item)])
    finally:
        await client.close()
