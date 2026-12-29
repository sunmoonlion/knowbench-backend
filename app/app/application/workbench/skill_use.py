"""Evidence of applying a selected Skill belongs to the broker, never to the provider."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import CapabilityError, skill_snapshot
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.tool_registry import ToolRegistration

FIELD = "sunmoon_skill_id"


def supports_basis(spec: dict[str, Any], packages: dict[str, Any] | None) -> bool:
    schema = spec["tool"]["inputSchema"]
    properties = schema.get("properties")
    # Do not mask provider fields, extend an open object, or alter formal parameters.
    return (
        bool(packages)
        and spec.get("execution_kind") in (None, "skill_script")
        and schema.get("type") == "object"
        and schema.get("additionalProperties") is False
        and isinstance(properties, dict)
        and FIELD not in properties
        and not schema.get("patternProperties")
    )


def input_schema(
    spec: dict[str, Any], packages: dict[str, Any] | None
) -> dict[str, Any]:
    schema = spec["tool"]["inputSchema"]
    if not supports_basis(spec, packages):
        return schema
    return {
        **schema,
        "properties": {
            **schema["properties"],
            FIELD: {
                "type": "string",
                "format": "uuid",
                "description": "Only when following a selected Skill. Read all of SKILL.md this turn first. This ID stays with the broker and grants no permission.",
            },
        },
    }


def separate(
    spec: dict[str, Any], runtime: dict[str, Any], arguments: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    if FIELD not in arguments or not supports_basis(spec, runtime.get("packages")):
        if spec.get("execution_kind") == "skill_script":
            source = spec["source_asset_id"]
            if source not in runtime.get("packages", {}):
                raise Forbidden("Package is outside this turn")
            return arguments, source
        return arguments, None
    native = arguments.copy()
    skill = native.pop(FIELD)
    if skill is None:
        raise Forbidden(
            "Do not pass a null sunmoon_skill_id. When following a Skill, "
            "read its full SKILL.md in this turn and use the listed ID. "
            "Only omit the field for an unrelated operation."
        )
    if not isinstance(skill, str) or skill not in runtime["packages"]:
        raise Forbidden("Skill is outside this turn")
    return native, skill


def step_operations(runtime: dict[str, Any]) -> frozenset[tuple[str, str]] | None:
    """Only the active step's bound tools are visible when reading instructions."""
    if not runtime.get("method"):
        return None
    return frozenset(
        (spec["service_url"], spec["tool"]["name"])
        for spec in runtime["tools"].values()
        if spec.get("service_url") and spec.get("connection_id")
    )


def _check_dependency(
    detail: dict[str, Any], intent: dict[str, Any], registered: ToolRegistration
) -> None:
    # The model's read receipt is not evidence for the account or contract.
    if registered.source != "mcp":
        return
    named = [
        r for r in detail.get("tool_requirements", []) if r["name"] == registered.name
    ]
    if named and not any(r["url"] == registered.service for r in named):
        raise Forbidden("The selected service differs from this Skill dependency")
    for need in named:
        if need["url"] != registered.service:
            continue
        if need.get("connection_id") not in (None, intent.get("connection_id")):
            raise Forbidden("The selected account differs from this Skill dependency")
        if need.get("descriptor_digest") not in (None, registered.descriptor_digest):
            raise Forbidden("The selected operation differs from this Skill dependency")


async def basis(
    repo: WorkbenchStore,
    owner: str,
    runtime: dict[str, Any],
    intent: dict[str, Any],
    skill_id: str,
    registered: ToolRegistration,
) -> dict[str, Any]:
    """Validate the original read at approval and before each actual send."""
    pin = runtime.get("packages", {}).get(skill_id)
    invocation = intent["invocation"]
    if (
        not pin
        or skill_id not in runtime["skills"]
        or invocation["turn_id"] != runtime["turn_id"]
    ):
        raise Forbidden("Skill is outside this turn")
    return await _verified_read(
        repo, owner, intent, skill_id, registered, pin, runtime["scope_id"]
    )


async def verify_original_read(
    repo: WorkbenchStore,
    owner: str,
    selection: dict[str, Any],
    intent: dict[str, Any],
    registered: ToolRegistration,
) -> None:
    """A file can be claimed after another turn has replaced the live runtime."""
    evidence = intent["skill_basis"]
    try:
        skill_id = str(UUID(evidence["skill_id"]))
        read_id = UUID(evidence["read_id"])
    except (KeyError, TypeError, ValueError, AttributeError):
        raise CapabilityError("Invalid Skill read evidence") from None
    snapshot = selection.get("skill_snapshot")
    pin = snapshot.get(skill_id) if isinstance(snapshot, dict) else None
    if (
        not isinstance(pin, dict)
        or not {"version", "revision", "digest"} <= pin.keys()
        or skill_id not in selection.get("skills", [])
        or selection.get("bindings", {}).get(skill_id) != pin.get("revision")
    ):
        raise CapabilityError("Original Skill selection changed")
    scope = await repo.instruction_read_scope(
        owner, intent["invocation"]["session_id"], read_id
    )
    if not scope:
        raise CapabilityError("Missing original Skill read")
    try:
        verified = await _verified_read(
            repo, owner, intent, skill_id, registered, pin, scope
        )
    except Forbidden:
        # Reading instructions in a later turn cannot repair an earlier receipt.
        raise CapabilityError("Original Skill read no longer applies") from None
    if evidence != verified:
        raise CapabilityError("Skill read evidence changed")


async def _verified_read(
    repo: WorkbenchStore,
    owner: str,
    intent: dict[str, Any],
    skill_id: str,
    registered: ToolRegistration,
    pin: dict[str, Any],
    scope: str,
) -> dict[str, Any]:
    invocation = intent["invocation"]
    asset = await repo.capability_asset(owner, skill_id, lock=True)
    detail = asset["detail"]
    if (
        asset["kind"] != "skill"
        or asset["status"] != "active"
        or asset["revision"] != pin["revision"]
        or detail["digest"] != pin["digest"]
        or ("version" in pin and pin != skill_snapshot(asset))
    ):
        raise CapabilityError("Selected Skill changed or was disabled")
    _check_dependency(detail, intent, registered)
    platform = detail.get("platform")
    if platform:
        op = intent.get("operation") or {}
        location = (op.get("browser") or op.get("local") or {}).get("location")
        from app.domain.workbench.platform_skills import LOCATIONS

        if location not in LOCATIONS.get(platform["slug"], ()):
            raise Forbidden("Skill does not apply to this operation")
    if (
        intent.get("execution_kind") == "skill_script"
        and skill_id != intent["source_asset_id"]
    ):
        raise Forbidden("Skill script belongs to another package")
    read_id = await repo.instruction_read(
        owner,
        invocation["session_id"],
        scope,
        invocation["turn_id"],
        skill_id,
        pin["revision"],
        pin["digest"],
    )
    if not read_id:
        raise Forbidden("Read the complete SKILL.md in this turn before applying it")
    return {"skill_id": skill_id, "read_id": read_id, "digest": pin["digest"]}
