"""Execute the same pinned program from an owner trial or a formal method."""

import base64

from pydantic import ValidationError

from app.domain.workbench.registry_sources import (
    ProgramEnvironment,
    RegisteredSource,
    SourceRevision,
)
from app.domain.workbench.script_contract_generated import (
    ResolvedScriptEnvironment,
    ScriptEnvironment,
    ScriptExecution,
)
from app.domain.workbench.script_io import arguments_file, script_outputs
from app.domain.workbench.tool_schema import schema_validator


def validate_program_input(source: RegisteredSource, arguments: dict):
    contract = source.program_contract
    if source.kind != "script" or contract is None:
        raise ValueError("Program contract is unavailable")
    if not contract.environment.is_baseline():
        raise ValueError(
            "The isolated executor cannot provide this program environment"
        )
    schema_validator(contract.input_schema, program=True).validate(arguments)
    return contract


def program_input(revision: SourceRevision, arguments: dict) -> dict:
    contract = validate_program_input(revision, arguments)
    entry = contract.entrypoint.path
    # The provider contract verifies the attached bytes against the original
    # registration digest, never against a digest supplied by the caller.
    return ScriptExecution.model_validate(
        {
            "path": entry,
            "environment": contract.environment.model_dump(mode="json"),
            "files": [
                {
                    "path": entry,
                    "data_base64": base64.b64encode(revision.content.encode()).decode(
                        "ascii"
                    ),
                    "sha256": revision.digest.removeprefix("sha256:"),
                }
            ],
            "inputs": [arguments_file(arguments)],
        }
    ).model_dump(mode="json")


def program_environment_fingerprint(environment: ProgramEnvironment) -> str:
    return ScriptEnvironment.model_validate(environment.model_dump()).fingerprint()


def validate_program_environment(receipt, source):
    if source.program_contract is None:
        raise ValueError("Program contract is unavailable")
    expected = source.program_contract.environment
    actual = (receipt or {}).get("environment")
    if not isinstance(actual, dict):
        raise ValueError("Execution receipt has no resolved program environment")
    mismatch = "Execution receipt does not match the pinned program environment"
    try:
        resolved = ResolvedScriptEnvironment.model_validate(actual)
    except ValidationError as exc:
        raise ValueError(mismatch) from exc
    if resolved.fingerprint != program_environment_fingerprint(expected):
        raise ValueError(mismatch)


def program_outputs(receipt: dict, source: RegisteredSource) -> dict:
    """Validate the same evidence before publishing a call and delivering its output."""
    if source.program_contract is None:
        raise ValueError("Program contract is unavailable")
    validate_program_environment(receipt, source)
    outputs = script_outputs(receipt)
    schema_validator(source.program_contract.output_schema, program=True).validate(
        outputs
    )
    return outputs
