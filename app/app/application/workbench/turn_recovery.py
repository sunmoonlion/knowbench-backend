"""Verify lost turn receipts on the original host without resuming or dispatching."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import TYPE_CHECKING

from app.application.workbench import collaboration_runtime
from app.application.workbench.default_agent import Assignment
from app.domain.workbench.ai_roles import INTERACTOR
from app.domain.workbench.engine_release import CODEX_VERSION
from app.domain.workbench.native_target import target_agrees
from app.domain.workbench.turn_history import (
    OriginalReply,
    original_reply,
    reasoning_id,
)

if TYPE_CHECKING:
    from app.application.workbench.runner import Runner

log = logging.getLogger(__name__)


def native_binding(
    session: dict,
    sandbox: dict,
    payload: dict,
    dispatch: dict,
    *,
    scope: str | None,
    tools: list[str] | None,
) -> dict:
    from app.domain.workbench.operation_needs import HELPER

    if (
        payload.get("operation_need")
        or (not scope and tools is not None)
        or (scope and tools not in ([], [HELPER]))
    ):
        raise ValueError(
            "Only an ordinary conversation can have a text-only recovery binding"
        )
    # Persist no duplicate user text, endpoint, token or host response.
    pinned = [
        str(session["id"]),
        session["state_version"],
        str(session["owner_actor_id"]),
        str(sandbox["id"]),
        sandbox["app_server_url"],
        sandbox["codex_version"],
        session["agent_target"],
        payload,
    ]
    context = {}
    if scope:
        context = {"capability_scope": scope, "execution_tools": tools}
        pinned.append(context)
    encoded = json.dumps(pinned, sort_keys=True, separators=(",", ":")).encode()
    return {
        **context,
        "thread_id": session["thread_id"],
        "agent_dispatch": dispatch,
        "binding_digest": hashlib.sha256(encoded).hexdigest(),
    }


def _matches(ticket: dict, session: dict, sandbox: dict) -> bool:
    proof = ticket["native_binding"]
    if (
        not isinstance(proof, dict)
        or not session.get("thread_id")
        or session["archived_at"]
        or session["active_task_id"]
        or session["wheel"] != "user"
        or str(session["sandbox_id"]) != str(sandbox["id"])
        or sandbox["status"] not in ("ready", "registered")
        or sandbox["codex_version"] != CODEX_VERSION
        or session["agent_target"] != "knowbench.default"
    ):
        return False
    assigned = Assignment.model_validate(proof["agent_dispatch"])
    prior = Assignment.model_validate(ticket["payload"]["agent_dispatch"])
    collaboration_runtime.runtime.select(assigned, target=session["agent_target"])
    return (
        assigned.require_role() == INTERACTOR
        and assigned.human_role == "session_owner"
        and prior.model_copy(update={"definition_version": assigned.definition_version})
        == assigned
        and proof
        == native_binding(
            session,
            sandbox,
            ticket["payload"],
            assigned.record(),
            scope=proof.get("capability_scope"),
            tools=proof.get("execution_tools"),
        )
    )


def _missing(
    events: list[dict], reply: OriginalReply, thread: str, ticket: dict
) -> tuple[bool, bool] | None:
    """Do not overwrite or duplicate a partial delivery already seen in this session."""
    answered = completed = False
    for event in events:
        kind = event["type"]
        data = event["payload"]
        if kind == "turn/identity_conflict" or kind.startswith(
            ("approval/", "interaction/", "turn/diff/", "turn/plan/")
        ):
            return None
        if kind not in {
            "item/started",
            "item/completed",
            "turn/started",
            "turn/completed",
            "thread/tokenUsage/updated",
        }:
            continue
        turn = data.get("turn") or {}
        if (
            not target_agrees(data, thread_id=thread, turn_id=reply.turn_id)
            or data.get("threadId") != thread
            or (data.get("turnId") or turn.get("id")) != reply.turn_id
            or data.get("turnId", reply.turn_id) != reply.turn_id
            or turn.get("id", reply.turn_id) != reply.turn_id
        ):
            return None
        if kind == "turn/completed":
            if (
                completed
                or turn.get("id") != reply.turn_id
                or turn.get("status") != "completed"
                or turn.get("error") is not None
            ):
                return None
            completed = True
        if kind.startswith("item/"):
            item = data.get("item") or {}
            if item.get("type") == "reasoning":
                key = reasoning_id(item)
                if key is None or key not in reply.reasoning_ids:
                    return None
                continue
            if (
                item.get("type") == "userMessage"
                and item.get("id") == reply.user_item_id
                and item.get("clientId") == ticket["request_id"]
                and item.get("content")
                == [
                    {
                        "type": "text",
                        "text": ticket["payload"]["text"],
                        "text_elements": [],
                    }
                ]
            ):
                continue
            if (
                item.get("type") != "agentMessage"
                or item.get("id") != reply.message_id
                or item.get("phase") not in (None, "final_answer")
                or item.get("delivery") is not None
            ):
                return None
            if kind == "item/completed":
                if answered or item.get("text") != reply.text:
                    return None
                answered = True
    return not answered, not completed


async def _read(runner: Runner, ticket: dict) -> OriginalReply | None:
    owner = str(ticket["owner_actor_id"])
    async with runner.stores() as repo:
        session = await repo.get_session(
            str(ticket["session_id"]), owner_actor_id=owner
        )
        sandbox = await repo.get_sandbox(
            str(ticket["sandbox_id"]), owner_actor_id=owner
        )
        if not _matches(ticket, session, sandbox):
            return None
    thread = ticket["native_binding"]["thread_id"]

    async def ignore(method, params):
        # A history connection cannot publish live events or incur new charges.
        pass

    async def reject(rid, method, params):
        await client.respond_error(rid, -32601, "History lookup only")

    client = runner.connector.open(
        sandbox, on_notification=ignore, on_server_request=reject, history_only=True
    )
    try:
        async with asyncio.timeout(6):
            await client.connect()
            result = await client.request(
                "thread/read", {"threadId": thread, "includeTurns": True}, timeout=4
            )
            return original_reply(
                result,
                thread_id=thread,
                request_id=ticket["request_id"],
                question=ticket["payload"]["text"],
            )
    finally:
        await client.close()


async def recover(runner: Runner, ticket: dict) -> None:
    """No local locks during I/O. Revalidate the claim, reader, session and proof on commit."""
    try:
        reply = await _read(runner, ticket)
        if not reply:
            return
        sid, owner = str(ticket["session_id"]), str(ticket["owner_actor_id"])
        async with runner.stores() as repo, repo.transaction():
            session = await repo.get_session(sid, owner_actor_id=owner, for_update=True)
            sandbox = await repo.get_sandbox(
                str(ticket["sandbox_id"]), owner_actor_id=owner, for_update=True
            )
            if not _matches(ticket, session, sandbox):
                return
            cursor = await repo.verify_turn_lookup(
                ticket, runner.runner_id, reply.turn_id
            )
            if cursor is None:
                return
            history = await repo.list_events(
                session_id=sid, after_cursor=cursor, limit=257
            )
            if len(history) > 256:
                return
            proof = ticket["native_binding"]
            thread = proof["thread_id"]
            missing = _missing(history, reply, thread, ticket)
            if missing is None:
                return
            events = [
                await repo.append_event(
                    session_id=sid,
                    kind="turn",
                    event_type="turn/accepted",
                    payload={
                        "thread_id": thread,
                        "command_id": str(ticket["command_id"]),
                        "request_id": ticket["request_id"],
                        "by": "user",
                        "agent_dispatch": proof["agent_dispatch"],
                        "execution_tools": proof.get("execution_tools"),
                        "turn": {"id": reply.turn_id},
                        "receipt_source": "thread_history",
                    },
                )
            ]
            if missing[0]:
                events.append(
                    await repo.append_event(
                        session_id=sid,
                        kind="item",
                        event_type="item/completed",
                        payload={
                            "threadId": thread,
                            "turnId": reply.turn_id,
                            "item": {
                                "type": "agentMessage",
                                "id": reply.message_id,
                                "text": reply.text,
                            },
                        },
                    )
                )
            if missing[1]:
                events.append(
                    await repo.append_event(
                        session_id=sid,
                        kind="turn",
                        event_type="turn/completed",
                        payload={
                            "threadId": thread,
                            "turn": {"id": reply.turn_id, "status": "completed"},
                        },
                    )
                )
            if scope := proof.get("capability_scope"):
                await repo.capability_runtime_event(
                    sid, scope, reply.turn_id, started=True
                )
                await repo.capability_runtime_event(
                    sid, scope, reply.turn_id, started=False
                )
            await repo.finish_turn_lookup(ticket, runner.runner_id)
        for event in events:
            await runner.publisher.publish(runner.publisher.session_channel(sid), event)
    # A failed read always leaves the original dispatch on hold.
    except Exception as exc:
        log.warning(
            "turn history check command=%s unavailable=%s",
            ticket["command_id"],
            type(exc).__name__,
        )
