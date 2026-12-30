"""Recheck the consumed formal approval at the adapter's send boundary."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.application.workbench.call_policy import authorize_operation
from app.application.workbench.script_budget import check_reservation
from app.application.workbench.tool_registry import registered_call
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.formal_host import host_intent_digest
from app.domain.workbench.formal_method_generated import MethodRef
from app.domain.workbench.incubation_tools import DispatchGrants
from app.domain.workbench.method_authorization import (
    MethodAuthorization,
    check_delegation,
)
from app.domain.workbench.states import TaskState

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def check_formal_dispatch(
    svc: Capabilities,
    owner: str,
    call: dict[str, Any],
    intent: dict[str, Any],
    *,
    grants: DispatchGrants | None = None,
    collecting: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    repo = svc.repo
    from app.domain.workbench.formal_model import is_probe_call

    host = intent.get("formal_host") or intent.get("formal_probe")
    if intent.get("execution_kind") == "formal_method_model":
        if (
            host
            or not isinstance(grants, MethodRef)
            or grants.model_dump(mode="json") != intent["formal_method"]["reference"]
        ):
            raise CapabilityError("Formal method qualification changed")
        grants = None
    elif isinstance(grants, MethodRef):
        raise CapabilityError("Conversation permission cannot authorize a task")
    if call.get("interaction_id") or intent.get("business_approval_ref"):
        from app.domain.workbench.formal_model import model_intent_digest

        identity = (
            host_intent_digest(intent)
            if intent.get("formal_host") and not is_probe_call(intent)
            else model_intent_digest(intent)
        )
        if identity != call["digest"]:
            raise CapabilityError("The approved formal action changed")
    function_probe = (
        intent.get("execution_kind") == "formal_probe"
        and (intent.get("registered_source") or {}).get("kind") == "service_function"
    )
    registered_function = (
        intent.get("execution_kind") == "formal_function" or function_probe
    )
    read = None
    if registered_function or intent.get("execution_kind") == "formal_script":
        if not host:
            raise CapabilityError("Missing formal host binding")

        probe = function_probe if registered_function else is_probe_call(intent)
        context = await svc.host_calls.context(
            owner,
            host["task_id"],
            host["attempt_id"],
            caller="model" if probe else "host",
            grants=grants,
            extraction_event=None
            if registered_function
            else intent.get("extraction_event"),
        )
        if probe:
            from app.application.workbench.formal_model_calls import (
                FormalModelCalls,
                bind_model_intent,
            )

            bind_model_intent(
                context, await FormalModelCalls(svc).existing_model(owner, call)
            )
        asset, registration = context.asset, context.registration
        if registered_function:
            if context.identity != call["digest"]:
                raise CapabilityError(
                    "Function registration, approval or data scope changed"
                )
            read = context.knowbase_read
        else:
            await check_reservation(repo, context.task, call, collecting=collecting)
            if (
                call["source_asset_id"] != context.intent["source_asset_id"]
                or context.identity != call["digest"]
                or not svc.script_executor
                or call["detail"]["script_quote"] != intent.get("script_quote")
            ):
                raise CapabilityError(
                    "Formal script approval or root budget reservation changed"
                )
    else:
        asset = await repo.capability_asset(owner, call["source_asset_id"], lock=True)
        registration = registered_call(asset, intent)
    if asset["status"] != "active" or asset["revision"] != intent["revision"]:
        raise CapabilityError("The approved connection changed")
    auth = intent.get("authorization") or {}
    call_id = auth.get("call_id")
    if not call_id:
        raise CapabilityError("Formal action authorization is unavailable")
    raw = await repo.method_authorization(owner, call_id)
    if raw is None:
        raise CapabilityError("Formal action authorization is unavailable")
    current = MethodAuthorization.model_validate(raw)
    now = datetime.now(UTC)
    origin = call["id"] if host else call["parent_call_id"]
    grant_id = (
        digest([origin, call["digest"], intent["business_approval_ref"]])
        if intent.get("business_approval_ref")
        else digest([origin, call["digest"]])
    )
    grant = next((g for g in current.grants if g.grant_id == grant_id), None)
    if (
        not grant
        or str(current.call_id) != auth.get("call_id")
        or grant.recipient_call_id != current.call_id
        or current.revoked
        or current.revision != auth.get("revision")
        or current.expires_at <= now
        or grant.expires_at <= now
        or not grant.matches_asset(registration.source, asset["id"], asset["revision"])
    ):
        raise CapabilityError("Formal action authorization changed or expired")
    ancestor = current
    seen = {ancestor.call_id}
    while ancestor.parent_call_id:
        if ancestor.parent_call_id in seen:
            raise CapabilityError("Formal authorization ancestry is invalid")
        seen.add(ancestor.parent_call_id)
        parent = await repo.method_authorization(owner, str(ancestor.parent_call_id))
        if parent is None:
            raise CapabilityError("Formal parent authorization is unavailable")
        parent = MethodAuthorization.model_validate(parent)
        check_delegation(parent, ancestor, now=now)
        ancestor = parent
    decision = authorize_operation(
        registration,
        intent["arguments"],
        paired=asset.get("detail", {}).get("paired"),
        operations=svc.operations,
        method=True,
        direct=intent.get("execution_kind") != "formal_method_model"
        and not is_probe_call(intent),
        access=intent["access"],
        operation_digest=grant.operation_digest,
    )
    if decision.operation != intent.get("operation"):
        raise CapabilityError("Formal action contents changed before dispatch")
    session = await repo.get_session(call["session_id"], owner_actor_id=owner)
    if intent.get("execution_kind") == "formal_method_model" or is_probe_call(intent):
        selected = await repo.capability_selection(owner, call["session_id"])
        runtime = selected["runtime"]
        invocation = intent["invocation"]
        if (
            runtime.get("status") != "applied"
            or runtime.get("aborted")
            or runtime.get("token_hash") != intent["runtime"]
            or selected["revision"] != intent["selection_revision"]
            or runtime.get("selection_revision") != selected["revision"]
            or runtime.get("turn_id") != invocation["turn_id"]
            or datetime.fromisoformat(runtime["expires_at"]) <= now
        ):
            raise CapabilityError("Formal model turn changed before dispatch")
        if intent.get("formal_method") and (
            session.get("thread_id") != invocation["thread_id"]
            or runtime.get("scope_id") != intent["formal_method"]["scope_id"]
        ):
            raise CapabilityError("Formal conversation scope changed before dispatch")
    if host:
        task = await repo.get_task(host["task_id"], owner_actor_id=owner)
        if (
            not registered_function
            and (
                task.get("pack_source") == "formal-expert"
                or (task.get("pack_snapshot") or {}).get("bindings")
            )
            and intent.get("execution_kind") != "formal_script"
        ):
            context = await svc.host_calls.context(
                owner, host["task_id"], host["attempt_id"], grants=grants
            )
            if context.identity != call["digest"]:
                raise CapabilityError(
                    "Incubation tool authority changed before dispatch"
                )
        if intent.get("business_approval_ref"):
            from app.application.workbench.business_actions import dispatch_decision
            from app.domain.workbench.formal_execution import host_snapshot

            ref, _ = await dispatch_decision(repo, host_snapshot(task), context)
            if (
                not ref
                or ref != intent["business_approval_ref"]
                or call.get("interaction_id")
            ):
                raise CapabilityError("No current decision for this operation")
        if (
            str(session.get("active_task_id")) != host["task_id"]
            or task["state"] != TaskState.RUNNING
            or task.get("cancel_requested_at")
            or str(task.get("active_attempt_id")) != host["attempt_id"]
        ):
            raise CapabilityError("Formal task changed before dispatch")
    elif session.get("active_task_id") or session["wheel"] != "user":
        raise CapabilityError("Formal conversation changed before dispatch")
    return asset, read
