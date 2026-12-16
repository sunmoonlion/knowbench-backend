"""Owner controls are serialized on the task. A stop request is not a stop receipt."""

from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.domain.workbench.errors import IdempotencyConflict, StaleStateVersion
from app.domain.workbench.match_requirements import digest

DECISION = "task/control_decided"


class CancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: UUID
    snapshot: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    revision: int = Field(strict=True, ge=0)
    action: Literal["cancel"]


def snapshot(task):
    # State versions also change on a heartbeat, a reply or a cost adjustment.
    # Bind to the admitted execution, not to those incidental writes.
    return digest(
        [
            "commission-control/v1",
            *(
                str(task.get(key))
                for key in (
                    "owner_actor_id",
                    "session_id",
                    "id",
                    "request_digest",
                    "profile_id",
                    "profile_version",
                    "pack_source",
                    "pack_digest",
                    "accepted_plan_version",
                    "workflow_version",
                )
            ),
        ]
    )


async def decisions(repo, task):
    return [
        ev["payload"]
        for ev in await repo.list_task_events(str(task["id"]), types=(DECISION,))
    ]


def cancellation(task, history, body):
    revision = history[-1]["revision"] if history else 0
    if body is None:
        body = CancelRequest(
            operation_id=uuid4(),
            snapshot=snapshot(task),
            revision=revision,
            action="cancel",
        )
    request = body.model_dump(mode="json")
    for decision in history:
        if decision["request"]["operation_id"] == request["operation_id"]:
            if decision["request"] != request:
                raise IdempotencyConflict("The original control request differs")
            return request, decision["result"]
    if body.snapshot != snapshot(task) or body.revision != revision:
        raise StaleStateVersion("Review the current execution and its control revision")
    return request, None


async def close_unsent(repo, task):
    """Task is locked. Only close work for which the adapter has no send claim."""
    from app.application.workbench.approved_dispatch import record_dispatch
    from app.application.workbench.script_budget import settle

    owner, task_id = str(task["owner_actor_id"]), str(task["id"])
    count = await repo.cancel_task_commands(str(task["session_id"]), task_id)
    unsent = {"awaiting_approval", "pending_dispatch"}
    for row in await repo.list_task_calls(owner, task_id):
        if (
            row["kind"] != "tool"
            or row["origin"] != "managed"
            or row["status"] not in unsent
        ):
            continue
        call = await repo.capability_call(owner, row["id"], lock=True)
        if call["status"] not in unsent or str(call["task_id"]) != task_id:
            continue
        approved = call["status"] == "pending_dispatch"
        if approved and call["detail"].get("execution_kind") == "formal_script":
            await settle(
                repo,
                owner,
                call["id"],
                amount=Decimal(0),
                evidence={"run_id": call["id"], "stage": "before_provisioning"},
            )
        await record_dispatch(
            repo, owner, call, "not_dispatched" if approved else "expired"
        )
    return count


async def record_cancel(repo, task, attempt, request, result, *, live, closed, reason):
    task_id, sid = str(task["id"]), str(task["session_id"])
    command = None
    if live and attempt:
        session = await repo.get_session(sid, for_update=True)
        thread = session.get("thread_id")
        turn = (attempt.get("refs") or {}).get("runtime_turn_id")
        if (
            thread
            and turn
            and task.get("thread_id") == thread == attempt.get("thread_id")
            and str(attempt["task_id"]) == task_id
            and str(attempt["session_id"]) == sid
            and str(task["active_attempt_id"]) == str(attempt["id"])
            and task["owner_actor_id"] == session["owner_actor_id"]
            and session["wheel"] == "user"
            and not session.get("active_task_id")
            and not session.get("archived_at")
        ):
            command = await repo.enqueue_command(
                session_id=sid,
                sandbox_id=str(session["sandbox_id"]),
                kind="turn.interrupt",
                payload={
                    "by": "platform" if reason else "user",
                    "task_id": task_id,
                    "attempt_id": str(attempt["id"]),
                    "turn_id": turn,
                    "thread_id": thread,
                    "operation_id": request["operation_id"],
                    "session_revision": session["state_version"],
                },
            )
    revision = request["revision"] + 1
    result = {
        **result,
        "operation_id": request["operation_id"],
        "control_revision": revision,
    }
    await repo.append_event(
        session_id=sid,
        task_id=task_id,
        kind="task",
        event_type=DECISION,
        payload={
            "request": request,
            "revision": revision,
            "result": result,
            "live": live,
            "attempt_id": str(attempt["id"]) if attempt else None,
            "interrupt_id": command,
            "closed_commands": closed,
            "retired_reason": reason,
        },
    )
    return result


async def view(repo, task, attempts):
    history = await decisions(repo, task)
    last = history[-1] if history else None
    base = {"snapshot": snapshot(task), "revision": last["revision"] if last else 0}
    if task["state"] != "CANCELLED":
        return base
    task_id = str(task["id"])
    status = "check"
    if last and last["request"]["action"] == "cancel":
        if not last["live"]:
            status = "none"
        elif last.get("interrupt_id"):
            status = await repo.task_interrupt_state(
                str(task["session_id"]), task_id, last["interrupt_id"]
            )
    pending = Decimal(str(task["budget"].get("reserved") or 0)) > 0
    for attempt in attempts:
        refs = attempt.get("refs") or {}
        if refs.get("usage_pending"):
            pending = True
        if last and last["live"] and last["attempt_id"] == str(attempt["id"]):
            turn = refs.get("runtime_turn_id")
            if not refs.get("usage_reconciled") and not (
                turn and turn in (attempt.get("turn_ids") or [])
            ):
                pending = True
    calls = [
        {
            "id": str(c["id"]),
            "parent_id": str(c["parent_call_id"]) if c.get("parent_call_id") else None,
            "attempt_id": str(c["attempt_id"]) if c.get("attempt_id") else None,
            "status": c["status"],
        }
        for c in await repo.list_task_calls(str(task["owner_actor_id"]), task_id)
        if c["kind"] == "tool" and c["origin"] == "managed"
    ]
    return {
        **base,
        "cancellation": {
            "turn": status,
            "fees_pending": pending
            or not last
            or any(c["status"] in ("dispatching", "unknown") for c in calls),
            "calls": calls,
        },
    }
