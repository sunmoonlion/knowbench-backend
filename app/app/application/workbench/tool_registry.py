"""API registration projections for platform definitions and user discovery snapshots."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from app.domain.workbench.capabilities import (
    CapabilityError,
    external_account,
    require_open_protocol,
    tool_key,
)
from app.domain.workbench.method_capabilities import (
    MethodCapabilities,
)
from app.domain.workbench.native_functions import BINDINGS, native_registration
from app.domain.workbench.operation_defaults import operation_pin, selection_proof
from app.domain.workbench.operation_labels import Label
from app.domain.workbench.skill_execution import script_tool
from app.domain.workbench.tool_operations import McpOperation, OperationCatalog
from app.domain.workbench.tool_registry import (
    ToolRegistration,
    ToolRegistry,
    connection_registration,
    connection_source,
    operation_held,
)


async def registered_functions(repo, *, data_available, name=None):
    bindings = {n: pin for n, pin in BINDINGS.items() if name is None or name == n}
    if not data_available:
        bindings = {n: pin for n, pin in bindings.items() if pin[0] != "knowbase"}
    rows = await repo.scene_function_revisions(bindings, scene="native")
    result = {}
    for revision in rows:
        result[revision.name] = (revision, native_registration(revision))
    return result


def mcp_catalog(url: str, tools: list[dict], *, protocol="mcp") -> ToolRegistry:
    """Generic discovery cannot assert a verified business operation or read scope."""
    require_open_protocol(protocol)
    if protocol != "mcp":
        raise CapabilityError("Unsupported registered connection protocol")
    return ToolRegistry.snapshot(protocol, url, tools)


def _review(
    catalog: OperationCatalog,
    asset: dict[str, Any],
    tool: dict[str, Any],
    policies: Mapping[str, McpOperation] | None = None,
) -> dict[str, Any]:
    """Explain the stored descriptor even when the account or action is on hold."""
    key = tool_key(asset["id"], tool["name"])
    policy = policies.get(key) if policies is not None else None
    if policy:
        digest = policy.descriptor_digest
    else:
        reg = ToolRegistration.discover(
            connection_source(asset), asset["detail"]["url"], tool
        )
        digest = reg.descriptor_digest
        try:
            policy = catalog.reviewed(reg)
            policy.require_location(asset["detail"])
        except CapabilityError:
            policy = None
    return {
        "descriptor_digest": digest,
        "operation_version": policy.version if policy else None,
        "agent_approved": bool(policy and policy.agent_approved),
        "direct_approved": bool(policy and policy.direct_approved),
        "verified_zero_cost": policy is not None
        and policy.formal_execution_cost is not None,
        "effect": policy.effect if policy else None,
        **(
            policy.resource_terms()
            if policy
            else {"resource_fields": [], "attachment_field": None}
        ),
        "eligibility": "inactive"
        if asset["status"] != "active"
        else "held"
        if operation_held(asset, tool["name"])
        else "active"
        if policy and (policies is None or key in policies)
        else "unverified",
    }


def operation_evidence(
    catalog: OperationCatalog,
    asset: dict[str, Any] | None,
    original: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    if not asset or asset["kind"] != "connection":
        return {}
    if not original:
        raise CapabilityError("The original connection is unavailable")
    return {
        tool["key"]: _review(catalog, original, tool)
        for tool in asset["detail"]["tools"]
    }


def operation_accounts(
    catalog: OperationCatalog,
    assets: Sequence[dict[str, Any]],
    policies: Mapping[str, McpOperation],
    labels: Mapping[str, Label],
    requirements: MethodCapabilities | None,
) -> list[dict[str, Any]]:
    """Keep incomplete listings visible even for an account with no prior tools."""
    from app.domain.workbench.method_capabilities import matches_tool

    accounts = []
    for asset in assets:
        if asset["kind"] != "connection" or external_account(asset):
            continue
        detail = asset["detail"]
        tools = []
        for tool in detail.get("tools", []):
            if requirements is not None and not matches_tool(requirements, asset, tool):
                continue
            key = tool_key(asset["id"], tool["name"])
            policy = policies.get(key)
            tools.append(
                {
                    **tool,
                    "key": key,
                    "selection_proof": selection_proof(
                        key, asset, operation_pin(asset, policy)
                    )
                    if policy
                    else None,
                    "label": labels.get(key),
                    **_review(catalog, asset, tool, policies),
                }
            )
        listing = (asset.get("mcp_sync") or {}).get("status")
        if not tools and (requirements is not None or listing in (None, "complete")):
            continue
        accounts.append(
            {
                "connection_id": asset["id"],
                "revision": asset["revision"],
                "connection_name": asset["name"],
                "account_label": detail["account_label"],
                "url": detail["url"],
                "paired": detail.get("paired"),
                "listing": listing,
                "tools": tools,
            }
        )
    return accounts


def registered_call(asset: dict, spec: dict) -> ToolRegistration:
    """Resolve against the current account's asset, then compare the frozen definition."""
    if spec.get("execution_kind") == "skill_script":
        tool = script_tool(asset) if asset["kind"] == "skill" else None
        if tool is None:
            raise CapabilityError("Skill has no registered script entrypoint")
        current = ToolRegistration.discover(
            "skill_script", asset["detail"]["digest"], tool
        )
    else:
        current = connection_registration(asset, spec["tool"].get("name"))
    frozen = ToolRegistration.discover(current.source, current.service, spec["tool"])
    if current.descriptor_digest != frozen.descriptor_digest:
        raise CapabilityError("Registered tool definition changed; prepare a new turn")
    return current
