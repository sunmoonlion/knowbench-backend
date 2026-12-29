"""One operation decision for platform, resource relay and managed adapters.

Host identity and resource-owner checks surround this decision; neither a tool
description nor a method declaration constitutes a user authorization. The
returned decision is evidence for the existing Interaction, not an approval.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from app.application.ports.mcp import McpPort
from app.application.ports.oauth import BeforeSend
from app.application.workbench.method_access import check_access
from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityOutcomeUnknown,
    digest,
)
from app.domain.workbench.service_functions import FunctionRevision
from app.domain.workbench.tool_operations import OperationCatalog
from app.domain.workbench.tool_registry import ToolRegistration


@dataclass(frozen=True)
class CallDecision:
    operation: dict[str, Any]
    requires_approval: bool


def authorize_operation(
    registration: ToolRegistration,
    arguments: dict[str, Any],
    *,
    operations: OperationCatalog | None = None,
    method: bool = False,
    direct: bool = False,
    native_function: FunctionRevision | None = None,
    access: dict | None = None,
    operation_digest: str | None = None,
    paired: dict | None = None,
) -> CallDecision:
    """Resolve only trusted adapters, fail closed on changed or missing mappings.

    External operations require a human decision or a matching, live scoped
    read receipt. Callers check the receipt only after verifying this policy.
    KnowBench and KnowBase functions retain their resource-owner checks at
    dispatch; they are not authorized by a remote readOnlyHint annotation.
    """
    registration.validate_arguments(arguments)
    if native_function is not None:
        from app.domain.workbench.native_functions import COMPUTE, native_registration

        if method or native_registration(native_function) != registration:
            raise CapabilityError(
                "Native function registration differs from the selected operation"
            )
        return CallDecision(
            {
                "operation": native_function.name,
                "effect": "write"
                if native_function.provider == "knowbench"
                and native_function.name in (COMPUTE, "request_data")
                else "read",
                "registered_source": native_function.model_dump(exclude={"contract"}),
                "required_permissions": native_function.contract.required_permissions,
                "arguments_digest": digest(arguments),
            },
            False,
        )
    if (
        registration.source in ("skill_script", "registered_script")
        and method
        and access
    ):
        if operations is None:
            raise CapabilityError("Script pricing policy is unavailable")
        policy = operations.formal_policy(registration)
        check_access(access, policy, arguments)
        return CallDecision(policy.resolve(arguments), True)
    if registration.source in ("mcp", "service_function"):
        if operations is None:
            raise CapabilityError("External operation policy is unavailable")
        policy = (
            operations.formal_policy(registration)
            if method and direct
            else operations.require(registration)
        )
        if operation_digest != policy.policy_digest:
            raise CapabilityError("Operation policy changed; prepare a new turn")
        operation = policy.resolve(arguments)
        if scope := operation.get("local"):
            if not paired or paired.get("location") != scope["location"]:
                raise CapabilityError("The reviewed Link location is required")
            operation["paired"] = paired
        elif paired:
            raise CapabilityError(
                "A paired device cannot use a different execution path"
            )
        if method:
            check_access(access, policy, arguments)
        return CallDecision(operation, True)
    if registration.source != "skill_script" or method:
        raise CapabilityError("Unsupported operation adapter")
    return CallDecision(
        {
            "policy_digest": digest(
                [
                    registration.source,
                    registration.tool_id,
                    registration.descriptor_digest,
                ]
            ),
            "capability_ref": registration.source,
            "version": registration.descriptor_digest,
            "operation": registration.name,
            "effect": "execute",
            "resources": [],
            "arguments_digest": digest(arguments),
        },
        True,
    )


def verify_managed_operation(
    operations: OperationCatalog,
    registered: ToolRegistration,
    connection: dict[str, Any],
    spec: dict[str, Any],
    intent: dict[str, Any],
) -> None:
    """Dispatch and model receipt reads use the very same operation terms."""
    decision = authorize_operation(
        registered,
        intent["arguments"],
        paired=connection["detail"].get("paired"),
        operations=operations,
        method=bool(intent.get("method")),
        access=spec.get("access"),
        operation_digest=spec.get("operation_digest"),
    )
    if not decision.requires_approval or decision.operation != intent.get("operation"):
        raise CapabilityError("Operation policy changed; request approval again")


async def send_mcp(
    remote: McpPort,
    url: str,
    token: str | None,
    name: str,
    arguments: dict[str, Any],
    *,
    before_send: BeforeSend,
) -> dict[str, Any]:
    """Check the original authorization after negotiation, once per dispatch."""
    dispatching = False
    try:
        async with asyncio.timeout(45), remote.open_call(url, token) as send:
            await before_send()
            dispatching = True
            return await send(name, arguments)
    except TimeoutError as exc:
        error_type = CapabilityOutcomeUnknown if dispatching else CapabilityError
        raise error_type("MCP operation timed out") from exc
