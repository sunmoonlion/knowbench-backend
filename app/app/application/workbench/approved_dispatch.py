"""The only recoverable boundary is a persisted, unclaimed business approval."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench import dispatch_authority, script_preparation
from app.domain.workbench.capabilities import (
    CapabilityError,
    external_account,
    require_open_protocol,
)
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.incubation_tools import DispatchGrants
from app.domain.workbench.skill_execution import execution_input, public_call
from app.domain.workbench.upstream_capacity import UPSTREAM_BUSY

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


class DispatchHeld(CapabilityError):
    """The original commission no longer permits a new dispatch."""


class DeferredBeforeSend(Exception):
    """Only the live adapter can prove its first business send has not begun."""


def deferred(call: dict[str, Any]) -> bool:
    retry_at = call.get("receipt_retry_at")
    return script_preparation.deferred(call) or bool(
        call.get("receipt_problem") == UPSTREAM_BUSY
        and retry_at
        and retry_at > datetime.now(UTC)
    )


async def defer_unsent(
    svc: Capabilities,
    owner: str,
    call: dict[str, Any],
    intent: dict[str, Any],
    *,
    busy: bool = False,
) -> dict[str, Any]:
    repo = svc.repo
    async with repo.transaction(independent=True):
        await svc.scope.lock_call(owner, call)
        current = await repo.capability_call(owner, call["id"], lock=True)
        if (
            current["status"] == "dispatching"
            and current["detail"] == intent
            and current["digest"] == call["digest"]
            and not intent.get("result")
        ):
            approved = bool(current.get("interaction_id") or envelope(current))
            if current.get("task_id"):
                task = await repo.get_task(
                    str(current["task_id"]), owner_actor_id=owner
                )
                approved = (
                    approved
                    and not task["cancel_requested_at"]
                    and str(task["active_attempt_id"]) == str(current["attempt_id"])
                )
            if approved:
                pending = await record_dispatch(
                    repo, owner, current, "pending_dispatch"
                )
                if busy:
                    await repo.record_call_poll(pending, UPSTREAM_BUSY, 10)
            elif busy:
                # A scoped read without its own approval cannot be replayed later.
                await record_dispatch(repo, owner, current, "not_dispatched")
        return public_call(await repo.capability_call(owner, call["id"]))


def envelope(call: dict[str, Any]) -> bool:
    intent = call["detail"]
    host = intent.get("formal_host") or {}
    return (
        not call.get("interaction_id")
        and bool(intent.get("business_approval_ref"))
        and intent.get("execution_kind")
        in ("formal_function", "formal_mcp", "formal_script", "formal_a2a")
        and host.get("task_id") == str(call.get("task_id"))
        and host.get("attempt_id") == str(call.get("attempt_id"))
    )


async def check_control(
    repo: WorkbenchStore,
    owner: str,
    call: dict[str, Any],
    *,
    revision: int | None = None,
) -> None:
    if not call.get("task_id"):
        return
    from app.application.workbench.collaboration_runtime import assignment_for

    task = await repo.get_task(
        str(call["task_id"]), owner_actor_id=owner, for_update=True
    )
    if task.get("cancel_requested_at") or str(task.get("active_attempt_id")) != str(
        call.get("attempt_id")
    ):
        raise CapabilityError("The step is no longer active")
    from app.application.workbench.commission_control import held

    if held(task) or revision is not None and task["control_revision"] != revision:
        raise DispatchHeld("The task schedule changed before dispatch")
    _, paused = await assignment_for(repo, str(task["id"]))
    if paused:
        raise CapabilityError("The step has been paused")


async def _verify(
    svc: Capabilities, owner: str, call: dict[str, Any], grants: DispatchGrants
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    intent = call["detail"]
    approval = call.get("business_decision") or {}
    kind = intent.get("execution_kind", "")
    if (
        call["kind"] != "tool"
        or (
            not envelope(call)
            and (
                not call.get("interaction_id")
                or approval.get("status") != "consumed"
                or approval.get("choice") not in ("accept", "accept_read_scope")
                or not approval.get("answer_id")
                or not approval.get("expires_at")
                or datetime.fromisoformat(approval["expires_at"]) <= datetime.now(UTC)
            )
        )
        or intent.get("result") is not None
        or kind in ("registry_script", "formal_instruction")
    ):
        raise CapabilityError("The original approval is no longer valid")
    require_open_protocol(kind, intent.get("tool", {}).get("name", ""))
    await check_control(svc.repo, owner, call)
    asset, read = await dispatch_authority.verified_adapter(
        svc, owner, call, intent, grants=grants
    )
    if external_account(asset):
        require_open_protocol("a2a")
    if asset["detail"].get("auth") == "bearer":
        # Verify local credential availability before committing the send claim.
        # Do not keep a decrypted credential in the queue or projection.
        await svc.library.bearer(owner, asset)
    script_input = None
    if kind == "skill_script":
        resources = await svc.repo.skill_package_files(owner, asset["id"])
        script_input = execution_input(asset, intent["arguments"], resources)
    return asset, read, script_input


async def record_dispatch(
    repo: WorkbenchStore, owner: str, call: dict[str, Any], status: str
) -> dict[str, Any]:
    await repo.update_call(owner, call["id"], status, call["detail"])
    if call["detail"].get("execution_kind") == "formal_method_model":
        await repo.update_call_status(owner, call["parent_call_id"], call["id"], status)
    await repo.append_event(
        session_id=call["session_id"],
        task_id=call.get("task_id"),
        attempt_id=call.get("attempt_id"),
        kind="tool",
        event_type="capability/action_dispatch",
        payload={
            "call_id": call["id"],
            "status": status,
            "subject_digest": call["digest"],
        },
    )
    # A collector may only mark the exact committed dispatch it observed.
    return await repo.capability_call(owner, call["id"])


async def dispatch(svc: Capabilities, owner: str, call_id: str) -> dict[str, Any]:
    repo = svc.repo
    async with repo.transaction(independent=True):
        peek = await repo.capability_call(owner, call_id)
    if peek["status"] != "pending_dispatch" or deferred(peek):
        return public_call(peek)
    if peek["detail"].get("execution_kind") == "registry_script":
        from app.application.workbench.source_tasks import dispatch_script

        await dispatch_script(svc, owner, peek)
        return public_call(await repo.capability_call(owner, call_id))
    try:
        grants = await dispatch_authority.grants(svc, owner, peek["detail"])
    except WorkbenchError:
        grants = None
    async with repo.transaction(independent=True):
        await svc.scope.lock_call(owner, peek)
        call = await repo.capability_call(owner, call_id, lock=True)
        if call.get("task_id"):
            from app.application.workbench.commission_control import held

            task = await repo.get_task(str(call["task_id"]), owner_actor_id=owner)
            if held(task):
                return public_call(call)
            call["dispatch_revision"] = task["control_revision"]
        if call["status"] != "pending_dispatch" or deferred(call):
            return public_call(call)
        # A pending hold is not a refusal. Wait before checking the funded
        # ceiling, then revalidate all dispatch authority under this lock.
        if (
            call["detail"].get("execution_kind") == "formal_script"
            and (call["detail"].get("script_quote") or {}).get("payment")
            == "simulation"
            and not await repo.funding_ready(call_id)
        ):
            return public_call(call)
        try:
            if grants is None or any(
                call.get(k) != peek.get(k)
                for k in ("task_id", "attempt_id", "session_id", "digest", "detail")
            ):
                raise CapabilityError(
                    "Authority or approval changed while qualifying the call"
                )
            asset, read, script_input = await _verify(svc, owner, call, grants)
        except WorkbenchError:
            if call["detail"].get("execution_kind") == "formal_script":
                from app.application.workbench.script_budget import settle

                await settle(
                    repo,
                    owner,
                    call_id,
                    amount=Decimal(0),
                    evidence={"run_id": call_id, "stage": "before_provisioning"},
                )
            return public_call(
                await record_dispatch(repo, owner, call, "not_dispatched")
            )
        call = await record_dispatch(repo, owner, call, "dispatching")
    if script_input is not None:
        return await svc.delivery.send(
            owner, call, asset, call["detail"], script_input=script_input
        )
    return await svc.delivery.send(owner, call, asset, call["detail"], read)
