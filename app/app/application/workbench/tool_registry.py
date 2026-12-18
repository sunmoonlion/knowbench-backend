"""API registration projections for platform definitions and user discovery snapshots."""

from app.domain.workbench.capabilities import (
    CapabilityError,
    require_open_protocol,
)
from app.domain.workbench.native_functions import BINDINGS, native_registration
from app.domain.workbench.skill_execution import script_tool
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


def operation_evidence(catalog, asset, original):
    """Only an exact platform policy match can describe an operation's effect."""
    if not asset or asset["kind"] != "connection":
        return {}
    evidence = {}
    for tool in asset["detail"]["tools"]:
        reg = ToolRegistration.discover(
            connection_source(asset), asset["detail"]["url"], tool
        )
        try:
            policy = catalog.require(reg)
            effect = policy.effect
        except CapabilityError:
            effect = None
            policy = None
        evidence[tool["key"]] = {
            "descriptor_digest": reg.descriptor_digest,
            "effect": effect,
            **(
                {"browser": policy.browser.preview()}
                if policy and policy.browser
                else {}
            ),
            "eligibility": "inactive"
            if asset["status"] != "active"
            else "held"
            if operation_held(original, tool["name"])
            else "active"
            if effect
            else "unverified",
        }
    return evidence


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
