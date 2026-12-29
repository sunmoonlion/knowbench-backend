"""Evidence of applying a selected Skill belongs to the broker, never to the provider."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import ValidationError

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import CapabilityError, digest, skill_snapshot
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.method_capabilities import ProgramPin
from app.domain.workbench.skill_programs import ProgramEvidence, ProgramUsage
from app.domain.workbench.tool_registry import ToolRegistration

FIELD = "sunmoon_skill_id"
PROGRAM_FIELD = "sunmoon_skill_usage"


def _can_extend(
    spec: dict[str, Any], packages: dict[str, Any] | None, field: str
) -> bool:
    schema = spec["tool"]["inputSchema"]
    properties = schema.get("properties")
    # Do not mask provider fields, extend an open object, or alter formal parameters.
    return (
        bool(packages)
        and schema.get("type") == "object"
        and schema.get("additionalProperties") is False
        and isinstance(properties, dict)
        and field not in properties
        and not schema.get("patternProperties")
    )


def supports_basis(spec: dict[str, Any], packages: dict[str, Any] | None) -> bool:
    return spec.get("execution_kind") in (None, "skill_script") and _can_extend(
        spec, packages, FIELD
    )


def supports_usage(spec: dict[str, Any], packages: dict[str, Any] | None) -> bool:
    return spec.get("execution_kind") == "conversation_program" and _can_extend(
        spec, packages, PROGRAM_FIELD
    )


def input_schema(
    spec: dict[str, Any], packages: dict[str, Any] | None
) -> dict[str, Any]:
    schema = spec["tool"]["inputSchema"]
    if supports_usage(spec, packages):
        return {
            **schema,
            "properties": {
                **schema["properties"],
                PROGRAM_FIELD: {
                    **ProgramUsage.model_json_schema(),
                    "description": "Only when using an applicable program dependency after reading all of SKILL.md. Copy the exact usage from skill_read. This stays with the broker.",
                },
            },
        }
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
    asset = await _current_skill(repo, owner, skill_id, pin)
    detail = asset["detail"]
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
    read_id = await _read_id(repo, owner, intent["invocation"], skill_id, pin, scope)
    return {"skill_id": skill_id, "read_id": read_id, "digest": pin["digest"]}


async def _current_skill(
    repo: WorkbenchStore, owner: str, skill_id: str, pin: dict[str, Any]
) -> dict[str, Any]:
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
    return asset


async def _read_id(
    repo: WorkbenchStore,
    owner: str,
    invocation: dict[str, str],
    skill_id: str,
    pin: dict[str, Any],
    scope: str,
) -> str:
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
    return str(read_id)


def separate_usage(
    spec: dict[str, Any], runtime: dict[str, Any], args: dict[str, Any]
) -> tuple[dict[str, Any], ProgramUsage | None]:
    if PROGRAM_FIELD not in args or PROGRAM_FIELD in spec["tool"]["inputSchema"].get(
        "properties", {}
    ):
        return args, None
    if not supports_usage(spec, runtime.get("packages")):
        raise Forbidden("This program does not offer Skill usage")
    native = args.copy()
    try:
        return native, ProgramUsage.model_validate(native.pop(PROGRAM_FIELD))
    except ValidationError:
        raise Forbidden("Missing or invalid program dependency") from None


def _usage(
    asset: dict[str, Any], scope: str, requirement: dict[str, Any]
) -> ProgramUsage:
    return ProgramUsage(
        skill_id=asset["id"], use=digest([scope, skill_snapshot(asset), requirement])
    )


def _targets(need: dict[str, Any], pin: dict[str, Any]) -> bool:
    return (
        "trigger" in need
        and bool(need.get("entry"))
        and all(need[k] == pin[k] for k in ProgramPin.model_fields)
        and ("entry_key" not in pin or need["entry"] == pin["entry_key"])
    )


def program_link(
    asset: dict[str, Any],
    runtime: dict[str, Any],
    tools: dict[str, dict[str, Any]],
    match: dict[str, Any],
    requirement: dict[str, Any],
) -> dict[str, Any]:
    if match["status"] == "matched":
        for key, spec in tools.items():
            if supports_usage(spec, runtime.get("packages")) and _targets(
                requirement, spec["program"]
            ):
                return {
                    "program_tool": key,
                    PROGRAM_FIELD: _usage(
                        asset, runtime["scope_id"], requirement
                    ).model_dump(mode="json"),
                }
    return {}


async def program_basis(
    repo: WorkbenchStore,
    owner: str,
    runtime: dict[str, Any],
    invocation: dict[str, str],
    usage: ProgramUsage,
    program: dict[str, Any],
    entry: str,
) -> ProgramEvidence:
    skill_id = str(usage.skill_id)
    pin = runtime.get("packages", {}).get(skill_id)
    if (
        not pin
        or skill_id not in runtime["skills"]
        or runtime["turn_id"] != invocation["turn_id"]
    ):
        raise Forbidden("Skill is outside this turn")
    asset = await _current_skill(repo, owner, skill_id, pin)
    scope = runtime["scope_id"]
    read_id = await _read_id(repo, owner, invocation, skill_id, pin, scope)
    found = [
        need
        for need in asset["detail"].get("program_requirements", [])
        if _targets(need, program)
        and need["entry"] == entry
        and _usage(asset, scope, need) == usage
    ]
    if len(found) != 1 or asset["detail"].get("platform"):
        raise Forbidden("Review this program entry and its original Skill use")
    need = found[0]
    return ProgramEvidence(
        **usage.model_dump(),
        name=asset["name"],
        version=asset["detail"]["version"],
        read_id=UUID(read_id),
        digest=pin["digest"],
        entry=entry,
        purpose=need["purpose"],
        trigger=need["trigger"],
    )
