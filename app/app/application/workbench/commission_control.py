"""Owner controls are serialized on the task. A stop request is not a stop receipt."""

from __future__ import annotations

from contextvars import ContextVar
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.engine_observation import EngineUse, Handshake
from app.domain.workbench.errors import IdempotencyConflict, StaleStateVersion
from app.domain.workbench.match_requirements import digest

if TYPE_CHECKING:
    from app.application.workbench.default_agent import Assignment


DECISION = "task/control_decided"
driver_revision: ContextVar[tuple[str, int] | None] = ContextVar(
    "driver_revision", default=None
)


class ScheduleChanged(Exception):
    """Leave the original step to the new owner decision."""


def clarification(interaction):
    return interaction["kind"] == "question" or (
        interaction["kind"] == "input"
        and not (interaction.get("prompt") or {}).get("options")
    )


def held(task):
    admitted = driver_revision.get()
    return bool(
        task.get("paused_at")
        or (
            admitted
            and admitted[0] == str(task["id"])
            and admitted[1] != task["control_revision"]
        )
    )


UNSENT_TURN = "paused_before_turn"


def dispatch_attempts(attempts):
    # Retain the original preparation in history without consuming a model round.
    return [a for a in attempts if a.get("failure_code") != UNSENT_TURN]


class DeviceUnavailable(RuntimeError):
    """The original device no longer meets this step's command requirements."""


async def admit_turn(
    repo: WorkbenchStore,
    expected: tuple[str, str],
    thread: str,
    *,
    assignment: Assignment | None,
    linked: dict[str, Any] | None,
    uses_device: bool,
    handshake: Handshake | None,
) -> bool:
    """Last durable decision before turn/start. Never retry an admitted attempt."""
    from app.application.workbench.ledger import Ledger
    from app.domain.workbench.formal_execution import is_formal_model
    from app.domain.workbench.states import AttemptState, TaskState

    task_id, aid = expected
    async with repo.transaction():
        task = await repo.get_task(task_id, for_update=True)
        attempt = await repo.get_attempt(aid, for_update=True)
        session = await repo.get_session(str(task["session_id"]), for_update=True)
        refs = attempt.get("refs") or {}
        if (
            str(task.get("active_attempt_id")) != aid
            or str(attempt["task_id"]) != task_id
            or attempt["status"] not in (AttemptState.CREATED, AttemptState.RUNNING)
            or task["state"] != TaskState.RUNNING
            or task.get("cancel_requested_at")
            or session["wheel"] != "runtime"
            or str(session["active_task_id"]) != task_id
            or session["thread_id"] != thread
            or task.get("thread_id") not in (None, thread)
            or refs.get("permission_revocation")
            or refs.get("runtime_turn_id")
            or "native_dispatch_revision" in refs
        ):
            raise StaleStateVersion("Original execution no longer accepts this turn")
        if held(task):
            led = Ledger(repo)
            await led.attempt_transition(
                aid, AttemptState.CANCELLED, failure_code=UNSENT_TURN
            )
            await led.transition(
                task_id, TaskState.QUEUED, reason={"code": UNSENT_TURN}
            )
            return False
        from app.application.workbench.turn_models import RouteWithheld

        if not handshake or not handshake.accepted:
            raise RouteWithheld()
        if uses_device:
            from app.domain.workbench.projects import (
                command_link_ready,
                matches_project_directory,
                workspace_allowed,
            )

            owner = str(session["owner_actor_id"])
            project = await repo.get_project(
                str(session["project_id"]), owner_actor_id=owner, for_update=True
            )
            env = await repo.get_environment(
                str(session["environment_id"]), owner_actor_id=owner, for_update=True
            )
            if not (
                command_link_ready(env)
                and matches_project_directory(session, project)
                and workspace_allowed(env, project["workspace_root"])
            ):
                raise DeviceUnavailable()
        if is_formal_model(task) or "formal_model_probe" in refs:
            from app.application.workbench.trial_models import require_probe_route

            if (
                not assignment
                or refs.get("agent_dispatch") != assignment.record()
                or "formal_model_probe" not in refs
                or not is_formal_model(task)
            ):
                raise RouteWithheld()
            await require_probe_route(repo, task, session, assignment, linked)
        await repo.update_attempt(
            aid,
            refs={
                **refs,
                "native_dispatch_revision": task["control_revision"],
                "engine_use": EngineUse(handshake, uses_device).record(),
            },
        )
        return True


class ControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: UUID
    snapshot: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    revision: int = Field(strict=True, ge=0)


class CancelRequest(ControlRequest):
    action: Literal["cancel"]


def snapshot(task):
    # State versions also change on a heartbeat, a reply or a cost adjustment.
    # Bind to the admitted execution, not to those incidental writes.
    return digest(
        [
            "commission-control/v1",
            (task["original_input"].get("client_context") or {}).get("queued_behind"),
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


def bind_request(task, history, body: ControlRequest):
    revision = task["control_revision"]
    if (history[-1]["revision"] if history else 0) != revision:
        raise StaleStateVersion("Control history and task do not agree")
    request = body.model_dump(mode="json")
    for decision in history:
        if decision["request"]["operation_id"] == request["operation_id"]:
            if decision["request"] != request:
                raise IdempotencyConflict("The original control request differs")
            return request, decision["result"]
    if body.snapshot != snapshot(task) or body.revision != revision:
        raise StaleStateVersion("Review the current execution and its control revision")
    return request, None


async def close_unsent_call(
    repo: WorkbenchStore, owner: str, call: dict[str, Any]
) -> None:
    """Task and call are locked and no adapter has an outstanding claim."""
    from app.application.workbench.approved_dispatch import record_dispatch
    from app.application.workbench.script_budget import settle

    approved = call["status"] == "pending_dispatch"
    if approved and call["detail"].get("execution_kind") in (
        "formal_script",
        "registry_script",
    ):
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


async def close_unsent(repo: WorkbenchStore, task: dict[str, Any]) -> int:
    """Task is locked. Only close work for which the adapter has no send claim."""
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
        await close_unsent_call(repo, owner, call)
    return len(count)


async def record_cancel(
    repo, task, attempt, request, result, *, live, closed, reason, runtime
):
    task_id, sid = str(task["id"]), str(task["session_id"])
    await repo.change_task_control(task_id, revision=request["revision"], paused=False)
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
            "source": "runtime" if runtime else "owner",
        },
    )
    return result


async def view(repo, task, attempts):
    history = await decisions(repo, task)
    last = history[-1] if history else None
    base = {"snapshot": snapshot(task), "revision": last["revision"] if last else 0}
    if task["state"] != "CANCELLED":
        blocked = []
        active = []
        native = None
        fees_pending = False
        if task.get("paused_at"):
            for attempt in attempts:
                refs = attempt.get("refs") or {}
                if refs.get("usage_pending"):
                    fees_pending = True
                if str(task.get("active_attempt_id")) != str(attempt["id"]):
                    continue
                if (
                    refs.get("runtime_turn_id")
                    or "native_dispatch_revision" in refs
                    or refs.get("instruction_request")
                ):
                    native = "awaiting" if refs.get("runtime_turn_id") else "check"
                    fees_pending = True
            blocked = [
                str(it["id"])
                for it in await repo.list_interactions(
                    session_id=str(task["session_id"]), status="pending"
                )
                if it["task_id"] == task["id"]
                and it["audience"] == "owner"
                and it["kind"] != "resource_permission"
                and not clarification(it)
            ]
            active = [
                {"id": str(c["id"]), "status": c["status"]}
                for c in await repo.list_task_calls(
                    str(task["owner_actor_id"]), str(task["id"])
                )
                if c["kind"] == "tool"
                and c["origin"] == "managed"
                and c["status"] in ("dispatching", "unknown", "pending_dispatch")
            ]
        return {
            **base,
            "paused": bool(task["paused_at"]),
            "queued_behind": (task["original_input"].get("client_context") or {}).get(
                "queued_behind"
            ),
            "held_interactions": blocked,
            "active_calls": active,
            "native_turn": native,
            "fees_pending": fees_pending
            or any(c["status"] in ("dispatching", "unknown") for c in active),
            "invalid_answers": last["result"].get("invalid_answers", [])
            if last
            else [],
        }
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
        if last and last.get("live") and last["attempt_id"] == str(attempt["id"]):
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


class ScheduleRequest(ControlRequest):
    action: Literal["pause", "resume"]


async def change_schedule(repo, task_id: str, owner: str, body: ScheduleRequest):
    from app.domain.workbench.formal_execution import uses_host_driver
    from app.domain.workbench.states import TASK_TERMINAL

    async with repo.transaction():
        task = await repo.get_task(task_id, owner_actor_id=owner, for_update=True)
        history = await decisions(repo, task)
        request, replay = bind_request(task, history, body)
        if replay is not None:
            return replay
        pause = body.action == "pause"
        if (
            task["state"] in TASK_TERMINAL
            or task.get("cancel_requested_at")
            or bool(task["paused_at"]) == pause
        ):
            raise StaleStateVersion(
                "Review the current task before changing its schedule"
            )
        sid = str(task["session_id"])
        session = await repo.get_session(sid, owner_actor_id=owner, for_update=True)
        queued = (task["original_input"].get("client_context") or {}).get(
            "queued_behind"
        )
        if (
            session.get("archived_at")
            or session.get("project_id") != task.get("project_id")
            or not queued
            and (
                str(session["active_task_id"]) != task_id
                or session["wheel"] != "runtime"
            )
        ):
            raise StaleStateVersion("The original task is no longer active here")
        revision = body.revision + 1
        await repo.change_task_control(task_id, revision=body.revision, paused=pause)
        held = []
        commands = []
        invalid = []
        if pause:
            for iid in await repo.cancel_task_commands(sid, task_id):
                if iid:
                    held.append(iid)
        elif not queued:
            saved = list(history[-1]["held"])
            for e in await repo.list_task_events(task_id, types=("task/answer_held",)):
                if e["payload"]["revision"] == body.revision:
                    saved.append(e["payload"]["interaction_id"])
            for iid in dict.fromkeys(saved):
                reply = await restore_answer(repo, task, session, iid)
                if reply:
                    commands.append(reply)
                else:
                    invalid.append(iid)
            if not invalid and not saved:
                if task.get("waiting_reason") == "ENVIRONMENT" and session.get(
                    "environment_id"
                ):
                    commands.append(
                        await repo.enqueue_command(
                            session_id=sid,
                            sandbox_id=str(session["sandbox_id"]),
                            kind="task.reconnect",
                            payload={
                                "task_id": task_id,
                                "environment_id": str(session["environment_id"]),
                            },
                        )
                    )
                elif (
                    task["state"] in ("RECEIVED", "VALIDATING", "QUEUED")
                    and not task.get("active_attempt_id")
                    or task["state"] == "RUNNING"
                    and uses_host_driver(task)
                ):
                    commands.append(
                        await repo.enqueue_command(
                            session_id=sid,
                            sandbox_id=str(session["sandbox_id"]),
                            kind="task.drive",
                            payload={"task_id": task_id, "resumed": True},
                        )
                    )
        result = {
            "task_id": task_id,
            "operation_id": request["operation_id"],
            "action": body.action,
            "paused": pause,
            "control_revision": revision,
            "invalid_answers": invalid,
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
                "held": held,
                "commands": commands,
                "attempt_id": str(task["active_attempt_id"])
                if task.get("active_attempt_id")
                else None,
            },
        )
        return result


async def restore_answer(repo, task, session, iid):
    from datetime import UTC, datetime

    from app.application.workbench.interactions import enqueue_answer

    owner = str(task["owner_actor_id"])
    row = await repo.get_interaction(iid, owner_actor_id=owner, for_update=True)
    subject = row["prompt"].get("subject") or {}
    if (
        row["status"] != "consumed"
        or str(row.get("responded_by")) != owner
        or row["task_id"] != task["id"]
        or row["session_id"] != task["session_id"]
        or not row["attempt_id"]
        or row["attempt_id"] != task.get("active_attempt_id")
        or not subject.get("request_id")
        or not subject.get("native_binding")
        or row["kind"] not in ("tool_approval", "question")
        or not row["expires_at"]
        or row["expires_at"] <= datetime.now(UTC)
    ):
        return None
    attempt = await repo.get_attempt(str(row["attempt_id"]))
    thread = session.get("thread_id")
    turn = (attempt.get("refs") or {}).get("runtime_turn_id")
    if not (
        thread
        and turn
        and attempt.get("thread_id") == thread == task["thread_id"]
        and attempt["task_id"] == task["id"]
        and attempt["status"] in ("RUNNING", "SUSPENDED")
        and subject.get("turnId", turn) == turn
        and subject.get("threadId", thread) == thread
    ):
        return None
    return await enqueue_answer(repo, row, session, row["response"])
