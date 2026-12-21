"""Resolve the identity of a frozen direct implementation and its reviewed policy."""

from app.domain.workbench.capabilities import CapabilityError, require_open_protocol
from app.domain.workbench.method_capabilities import verify_program_caller
from app.domain.workbench.tool_registry import (
    ToolRegistration,
    connection_registration,
    connection_source,
)

# These are the runner's direct formal-method adapters. Platform definitions
# require a reviewed host adapter before they can be dispatched as a method.
DIRECT_HOST_ADAPTERS = {
    "mcp": "formal_mcp",
    "service_function": "formal_function",
    "skill_script": "formal_script",
    "registered_script": "formal_script",
    "registered_instruction": "formal_instruction",
    "skill_instruction": "formal_instruction",
}


def host_kind(source, *, instruction_leaf=False):
    require_open_protocol(source.kind)
    adapter = DIRECT_HOST_ADAPTERS.get(source.kind)
    if adapter is None or (adapter == "formal_instruction" and not instruction_leaf):
        raise CapabilityError("No formal host adapter for this implementation")
    return adapter


def function_evidence_adapter(draft):
    if "model" in draft.allowed_callers:
        return "knowbench/formal-function-caller-probe/v1"
    return "knowbench/formal-function-host/v1"


def script_registration(draft):
    source = draft.source
    procedure = draft.definition.procedure
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {k: v.schema_ for k, v in procedure.inputs.items()},
        "required": [
            k
            for k, v in procedure.inputs.items()
            if v.required or v.on_missing != "omit"
        ],
    }
    return ToolRegistration.discover(
        source.kind,
        source.digest,
        {
            "name": "skill_run",
            "description": f"Execute the registered script {source.entry}"
            if source.kind == "registered_script"
            else f"Execute the installed entry {source.entry}",
            "inputSchema": schema,
        },
    )


def retained_registration(draft, tool):
    source = draft.source
    if source.kind == "service_function":
        from app.domain.workbench.data_function import registration

        return registration(source, tool)
    if host_kind(source) == "formal_script":
        registration = script_registration(draft)
        if tool != registration.descriptor():
            raise CapabilityError("Script interface or frozen entry changed")
        return registration
    registration = ToolRegistration.discover(source.kind, source.source, tool)
    if (
        registration.name != source.entry
        or source.digest != "sha256:" + registration.descriptor_digest
    ):
        raise CapabilityError("Connection interface differs from its frozen source")
    return registration


def check_program_caller(draft, registration):
    contract = registration.program_contract if registration else None
    if contract is None:
        raise CapabilityError("A registered program requires its pinned interface")
    try:
        verify_program_caller(
            contract.caller_limit,
            extraction=draft.definition.procedure.program_extraction is not None,
        )
    except ValueError as exc:
        raise CapabilityError(str(exc)) from exc


def live_registration(draft, asset):
    source = draft.source
    require_open_protocol(source.kind)
    if source.kind == "service_function" and asset["kind"] == "service_function":
        from app.domain.workbench.data_function import descriptor, registration

        return registration(source, descriptor(asset["function"]))
    if source.kind == "registered_script" and asset["kind"] == source.kind:
        check_program_caller(draft, asset.get("program"))
        return script_registration(draft)
    if source.kind == "skill_script" and asset["kind"] == "skill":
        # The licensed manifest and exact asset revision are verified by FormalMethods._source.
        return script_registration(draft)
    if (
        source.kind == "mcp"
        and asset["kind"] == "connection"
        and asset["detail"]["url"] == source.source
    ):
        if connection_source(asset) == source.kind:
            registration = connection_registration(asset, source.entry)
            if source.digest != "sha256:" + registration.descriptor_digest:
                raise CapabilityError(
                    "Connection interface differs from its frozen source"
                )
            return registration
    raise CapabilityError("The registered formal implementation is unavailable")


def matches_retained_tool(call, source) -> bool:
    """Verify the descriptor kept with the approved action without live discovery."""
    if not call_matches_source(call, source):
        return False
    tool = call["detail"]["tool"]
    if source.kind == "service_function":
        from app.domain.workbench.data_function import registration

        retained = registration(source, tool)
    elif source.kind in ("mcp", "a2a"):
        retained = ToolRegistration.discover(source.kind, source.source, tool)
        if (
            retained.name != source.entry
            or source.digest != "sha256:" + retained.descriptor_digest
        ):
            return False
    else:
        retained = ToolRegistration.discover(source.kind, source.digest, tool)
        if retained.name != (
            "instruction_responses" if source.is_instruction else "skill_run"
        ):
            return False
    return (
        retained.descriptor() == tool
        and retained.tool_id == call["registration_id"]
        and retained.descriptor_digest == call["registration_digest"]
    )


def call_matches_source(call, source):
    asset = call.get("source_asset_id")
    connection = call.get("connection_id")
    if source.kind in (
        "registered_script",
        "registered_instruction",
        "service_function",
    ):
        return source.asset_id is None and asset is None and connection is None
    if source.asset_id is None or str(asset) != str(source.asset_id):
        return False
    if source.kind in ("skill_script", "skill_instruction"):
        return connection is None
    return source.kind in ("mcp", "a2a") and str(connection) == str(source.asset_id)
