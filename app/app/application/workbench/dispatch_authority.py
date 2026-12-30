"""Revalidate the selected operation, formal grants and original dispatch receipt."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.application.workbench import script_stops, skill_use
from app.application.workbench.call_policy import (
    verify_managed_operation,
)
from app.application.workbench.method_capabilities import (
    check_runtime_method,
)
from app.application.workbench.tool_registry import (
    registered_call,
)
from app.domain.workbench.call_approval import read_offer
from app.domain.workbench.capabilities import (
    CapabilityError,
)
from app.domain.workbench.execution_receipts import check_target
from app.domain.workbench.formal_method_generated import MethodRef
from app.domain.workbench.incubation_tools import DispatchGrants
from app.domain.workbench.states import (
    Wheel,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def check_managed_action(
    svc: Capabilities,
    owner: str,
    call: dict[str, Any],
    connection: dict[str, Any],
    selected: dict[str, Any] | None,
    intent: dict[str, Any],
) -> None:
    from app.application.workbench.business_approval import require_action_context

    session = await svc.repo.get_session(call["session_id"], owner_actor_id=owner)
    if not selected:
        raise CapabilityError("The approved selection is unavailable")
    key = require_action_context(session, selected, connection, call, intent)
    if not intent.get("method") and (
        session["wheel"] != Wheel.user
        or session.get("active_task_id")
        or not await svc.repo.is_accepted_user_turn(
            session_id=call["session_id"],
            thread_id=intent["invocation"]["thread_id"],
            turn_id=intent["invocation"]["turn_id"],
        )
    ):
        raise CapabilityError("The approved chat turn is no longer active")
    await check_runtime_method(
        svc.repo,
        owner,
        session,
        selected["runtime"],
        lock=True,
        resource_delegations=svc.resource_delegations,
    )
    if intent.get("method") != selected["runtime"].get("method"):
        raise CapabilityError("Method approval belongs to another execution")
    spec = selected["runtime"].get("tools", {}).get(key, {})
    if intent.get("method") and spec.get("access") != intent.get("access"):
        raise CapabilityError("Method permission changed after approval was requested")
    from app.application.workbench import lookup_views

    registered = registered_call(connection, intent)
    await lookup_views.verify(svc, owner, intent)
    if intent.get("execution_kind") == "skill_script":
        package = intent["source_asset_id"]
        message = selected["runtime"].get("message") or {}
        if not intent.get("skill_basis") or "script:" + package not in message.get(
            "refs", ()
        ):
            raise CapabilityError("Unconfirmed package script or missing Skill read")
    if basis := intent.get("skill_basis"):
        if basis != await skill_use.basis(
            svc.repo,
            owner,
            selected["runtime"],
            intent,
            basis["skill_id"],
            registered,
        ):
            raise CapabilityError("Skill read evidence changed")
    if intent.get("read_offer_key"):
        offer = await read_offer(svc.repo, owner, intent, selected["runtime"], key)
        if (
            offer.get("read_offer_key") != intent["read_offer_key"]
            or offer["read_offer_until"] != intent["read_offer_until"]
        ):
            raise CapabilityError("The method read authorization or its term changed")
    verify_managed_operation(svc.operations, registered, connection, spec, intent)


async def grants(
    svc: Capabilities, owner: str, intent: dict[str, Any]
) -> DispatchGrants:
    # Remote eligibility probes never run while holding a session lock.
    if intent.get("execution_kind") == "formal_method_model":
        reference = intent["formal_method"]["reference"]
        await svc.choices.require_formal_use(owner, reference)
        return MethodRef.model_validate(reference)
    host = intent.get("formal_host")
    if not host:
        return {}
    return await svc.formal_sources.registry.task_grants(host["task_id"], owner=owner)


async def verified_adapter(
    svc: Capabilities,
    owner: str,
    current: dict[str, Any],
    intent: dict[str, Any],
    *,
    grants: DispatchGrants | None,
    collecting: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    selected = await svc.repo.capability_selection(
        owner, current["session_id"], lock=True
    )
    if (
        intent.get("execution_kind") == "skill_script"
        and svc.operations.script_tariff
        and svc.operations.script_tariff.per_container_second
    ):
        raise CapabilityError(
            "Metered script execution requires an approved root budget"
        )
    if intent.get("execution_kind") in ("skill_script", "formal_script"):
        if not svc.script_executor:
            raise CapabilityError("The approved executor is unavailable")
        check_target(svc.script_executor.target, intent)
    if current["detail"] != intent or (
        intent.get("execution_kind") in ("formal_script", "skill_script")
        and script_stops.stop_marker(intent)
    ):
        raise CapabilityError("The dispatch receipt changed")
    if current.get("read_scope_key") and (
        current["read_revoked_at"] or current["read_scope_until"] <= datetime.now(UTC)
    ):
        raise CapabilityError("The read approval expired or was revoked")
    if intent.get("execution_kind") in (
        "formal_function",
        "formal_mcp",
        "formal_a2a",
        "formal_script",
        "formal_probe",
        "formal_method_model",
    ):
        from app.application.workbench.formal_dispatch_authority import (
            check_formal_dispatch,
        )

        return await check_formal_dispatch(
            svc, owner, current, intent, grants=grants, collecting=collecting
        )
    asset = await svc.repo.capability_asset(
        owner, current["source_asset_id"], lock=True
    )
    await check_managed_action(svc, owner, current, asset, selected, intent)
    if intent.get("read_approval_id") and not await svc.repo.active_call_read_scope(
        owner,
        current["session_id"],
        intent["read_offer_key"],
        intent["operation"]["resources"],
        origin=intent["read_approval_id"],
    ):
        raise CapabilityError("The read scope expired or was revoked")

    return asset, None
