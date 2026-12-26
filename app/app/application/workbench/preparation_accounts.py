"""Bind an account to a selected tool instance. A choice never grants access."""

from __future__ import annotations

from typing import Any

from app.application.workbench.method_access import check_requirement
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.formal_method_generated import (
    ImplementationRef,
    is_material_read_implementation,
)
from app.domain.workbench.formal_method_plan_generated import BatchItem
from app.domain.workbench.match_requirements import digest
from app.domain.workbench.method_authorization import covers_requirement
from app.domain.workbench.method_capabilities import (
    AccessRequirement,
)
from app.domain.workbench.tool_operations import McpOperation, OperationCatalog
from app.domain.workbench.tool_registry import ToolRegistration, connection_registration


def _objects(node):
    return {
        name: item.binding.object_id
        for name, item in node.step.inputs.items()
        if isinstance(item.binding, BatchItem)
    }


def slot_of(root, node, need):
    return digest(
        [
            root,
            node.path,
            _objects(node),
            node.reference.model_dump(mode="json"),
            need.model_dump(mode="json"),
        ]
    )


def exact_policy(
    asset: dict[str, Any],
    operations: OperationCatalog,
    impl: ImplementationRef,
    need: AccessRequirement,
) -> tuple[ToolRegistration, McpOperation]:
    registration = connection_registration(asset, impl.entry)
    if (
        registration.source != impl.kind
        or registration.service != impl.source
        or "sha256:" + registration.descriptor_digest != impl.digest
    ):
        raise CapabilityError("Connection does not match the selected method")
    policy = operations.formal_policy(registration)
    if not isinstance(policy, McpOperation):
        raise CapabilityError("The selected connection requires a reviewed operation")
    policy.require_location(asset["detail"])
    if policy.version != impl.version or policy.formal_lookup() != impl.lookup:
        raise CapabilityError("Connection policy is no longer valid")
    check_requirement(need, policy)
    return registration, policy


def _covered(node, parents, need):
    path = node.parent_path
    while True:
        if not any(
            covers_requirement(r, need) for r in parents[path].access_requirements
        ):
            return False
        if not path:
            return True
        path = path[:-1]


def account_choices(root, definition, graph, assets, operations):
    choices = {}
    rows = []
    parents = {(): definition}
    for node in graph.nodes if graph else ():
        if node.kind != "tool":
            parents[node.path] = node.definition
            continue
        impl = node.definition.procedure.implementation
        requirements = node.definition.access_requirements
        for need in requirements:
            key = slot_of(root, node, need)
            transfer = need.data_transfer
            mode = (
                "account"
                if impl.kind == "mcp"
                else "material"
                if is_material_read_implementation(impl)
                else "runtime"
            )
            rows.append(
                dict(
                    key=key,
                    mode=mode,
                    path=list(node.path),
                    objects=_objects(node),
                    title=node.definition.capability_declaration.title,
                    requirement=need.requirement_id,
                    purpose=transfer.purpose,
                    destination=transfer.destination,
                    fields=list(transfer.argument_fields),
                    operations=list(need.operations),
                )
            )
            if mode != "account":
                continue
            options = choices[key] = []
            if len(requirements) != 1 or not _covered(node, parents, need):
                continue
            for asset in assets:
                if asset["kind"] != "connection" or asset["status"] != "active":
                    continue
                try:
                    _, policy = exact_policy(asset, operations, impl, need)
                except CapabilityError:
                    continue
                options.append(
                    {
                        "pin": {
                            "asset_id": str(asset["id"]),
                            "revision": asset["revision"],
                            "policies_digest": digest([key, policy.policy_digest]),
                        },
                        "name": asset["name"],
                        "account_label": asset["detail"].get("account_label") or "",
                    }
                )
    return rows, choices
