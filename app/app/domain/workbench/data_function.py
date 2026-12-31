"""Project the registered provider interface into the host's formal argument contract."""

from copy import deepcopy

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.knowbase_queries import QUERY_BINDINGS
from app.domain.workbench.tool_registry import ToolRegistration

DATA_QUERIES = frozenset(QUERY_BINDINGS)


def query_version(name):
    if name not in QUERY_BINDINGS:
        raise CapabilityError("Unsupported KnowBase query")
    return QUERY_BINDINGS[name][0]


def query_path(name):
    return f"/api/internal/v1/functions/{name}/{query_version(name)}"


def destination(name):
    return "https://knowbase" + query_path(name)


def require_data_source(source):
    if (
        source.entry in {"read_input", "lookup", "describe_items", "list_library"}
        or source.entry not in DATA_QUERIES
        or (
            source.kind,
            source.source,
            source.version,
        )
        != (
            "service_function",
            "knowbase",
            str(query_version(source.entry)),
        )
    ):
        raise CapabilityError("Unsupported service function revision")


def verify_revision(revision):
    if (
        (revision.provider, revision.version)
        != ("knowbase", query_version(revision.name))
        or revision.contract.operation != revision.name
        or revision.contract.required_permissions != [QUERY_BINDINGS[revision.name][1]]
    ):
        raise CapabilityError(
            "Function registration differs from the supported operation"
        )


def project_input_owner(schema, *, native):
    # The provider requires one private run or session. A formal call is
    # already bound to its run. Only native tools expose the public selectors.
    if schema.pop("oneOf", None) != [{"required": ["run"]}, {"required": ["session"]}]:
        raise CapabilityError("Invalid input scope contract")
    if native:
        schema["oneOf"] = [
            {"properties": {key: schema["properties"][key]}, "required": [key]}
            for key in ("task", "conversation")
        ]


def descriptor(revision):
    verify_revision(revision)
    schema = deepcopy(revision.contract.input_schema)
    # Only the host may translate the approved scope into the provider's actual grant.
    if not isinstance(schema.get("properties"), dict) or (
        revision.name != "read_method_input" and "scope" not in schema["properties"]
    ):
        raise CapabilityError("Data query requires a registered scope argument")
    for name in ("run", "session"):
        schema["properties"].pop(name, None)
    if revision.name == "list_inputs":
        project_input_owner(schema, native=False)
    schema["additionalProperties"] = False
    if revision.name != "read_method_input":
        schema["required"] = sorted(set(schema.get("required", [])) | {"scope"})
    return {
        "name": revision.name,
        "description": revision.contract.description,
        "inputSchema": schema,
    }


def registration(source, tool):
    require_data_source(source)
    if tool.get("name") != source.entry:
        raise CapabilityError("Function name differs from the pinned source")
    return ToolRegistration.discover(
        "service_function", destination(source.entry), tool
    )
