"""Execute the same pinned program from an owner trial or a formal method."""

import base64
import json
from collections.abc import Sequence
from dataclasses import dataclass

from jsonschema.exceptions import ValidationError as JsonSchemaValidationError
from pydantic import ValidationError

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.environment_checks import satisfies
from app.domain.workbench.program_drafts import ProgramSource
from app.domain.workbench.program_inbox import OriginalPin
from app.domain.workbench.registry_sources import (
    ProgramEnvironment,
    SourceDraft,
    SourceRevision,
)
from app.domain.workbench.script_contract_generated import (
    ProgramImage,
    ResolvedScriptEnvironment,
    ScriptEnvironment,
    ScriptExecution,
)
from app.domain.workbench.script_io import (
    OutputError,
    argument_bytes,
    arguments_file,
    script_outputs,
)
from app.domain.workbench.tool_schema import schema_validator


@dataclass(frozen=True, slots=True)
class ProgramJob:
    """Execution evidence shared by result checks and original file accounting."""

    source: ProgramSource
    arguments: dict
    originals: Sequence[OriginalPin]
    image: ProgramImage | None
    entry_key: str | None


def approved_program_image(intent: dict[str, object]) -> ProgramImage | None:
    return (
        ProgramImage.model_validate(intent["program_image"])
        if "program_image" in intent
        else None
    )


def program_environment(environment: ProgramEnvironment, image: ProgramImage | None):
    if image is None and environment.is_baseline():
        return ScriptEnvironment.model_validate(environment.model_dump())
    if image and satisfies(image, environment.model_dump()):
        return image
    raise ValueError("The isolated executor cannot provide this program environment")


def validate_program_input(
    source: ProgramSource | SourceDraft,
    arguments: dict,
    image=None,
    *,
    entry_key: str | None = None,
):
    contract = source.program_contract
    if source.kind != "script" or contract is None:
        raise ValueError("Program contract is unavailable")
    environment = program_environment(contract.environment, image)
    schema_validator(contract.input_schema, program=True).validate(arguments)
    entry = contract.resolve_entry(entry_key)
    if entry.kind == "cli":
        if entry.input_mode == "stdin" and len(argument_bytes(arguments)) > 32000:
            raise ValueError("Program input exceeds the stdin limit")
        if entry.input_mode == "options":
            for field, value in arguments.items():
                text = (
                    value
                    if isinstance(value, str)
                    else json.dumps(value, allow_nan=False)
                )
                if "\x00" in text or len(entry.bindings[field]) + 1 + len(text) > 2000:
                    raise ValueError("Invalid CLI argument")
    return entry, environment


def admit_program_input(
    source: ProgramSource | SourceDraft,
    arguments: dict,
    image=None,
    *,
    entry_key: str | None = None,
):
    """Use the same admission check for trial and method before reserving a job."""
    try:
        validate_program_input(source, arguments, image, entry_key=entry_key)
    except (ValueError, JsonSchemaValidationError) as exc:
        raise CapabilityError(
            "Program arguments do not satisfy the fixed input contract"
        ) from exc


def program_input(
    revision: SourceRevision | SourceDraft,
    arguments: dict,
    image=None,
    *,
    originals=(),
    entry_key: str | None = None,
) -> dict:
    launch, environment = validate_program_input(
        revision, arguments, image, entry_key=entry_key
    )
    entry = launch.path
    # The provider contract verifies the attached bytes against the original
    # content digest, never against a digest supplied by the caller.
    checksum = (
        revision.content_digest()
        if isinstance(revision, SourceDraft)
        else revision.digest
    )
    return ScriptExecution.model_validate(
        {
            "path": entry,
            "invocation": None if launch.kind == "script_file" else launch,
            "environment": environment.model_dump(mode="json"),
            "files": [
                {
                    "path": entry,
                    "data_base64": base64.b64encode(revision.content.encode()).decode(
                        "ascii"
                    ),
                    "sha256": checksum.removeprefix("sha256:"),
                }
            ],
            "inputs": [arguments_file(arguments), *originals],
        }
    ).model_dump(mode="json")


def program_environment_fingerprint(environment: ProgramEnvironment, image=None) -> str:
    return program_environment(environment, image).fingerprint()


def validate_program_environment(
    receipt, source, image=None
) -> ResolvedScriptEnvironment:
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
    if resolved.fingerprint != program_environment_fingerprint(expected, image):
        raise ValueError(mismatch)
    return resolved


def program_outputs(
    receipt: dict,
    source: ProgramSource | SourceDraft,
    image=None,
    *,
    archived=False,
    entry_key: str | None = None,
) -> dict:
    """Validate the same evidence before publishing a call and delivering its output."""
    if source.program_contract is None:
        raise ValueError("Program contract is unavailable")
    try:
        validate_program_environment(receipt, source, image)
    except ValueError as exc:
        raise OutputError(
            "environment",
            "Execution receipt does not match the pinned program environment",
        ) from exc
    try:
        entry = source.program_contract.resolve_entry(entry_key)
    except ValueError as exc:
        raise OutputError("entry", "Unrecognized program entrypoint") from exc
    expected = None if entry.kind == "script_file" else entry.fingerprint()
    if receipt.get("invocation_fingerprint") != expected:
        raise OutputError(
            "entry", "Execution receipt does not match the pinned program entrypoint"
        )
    outputs = script_outputs(
        receipt,
        stdout_delivery=entry.kind == "cli" and entry.result == "json_stdout",
        archived=archived,
    )
    try:
        schema_validator(source.program_contract.output_schema, program=True).validate(
            outputs
        )
    except JsonSchemaValidationError as exc:
        raise OutputError(
            "schema", "Program output does not match the pinned schema"
        ) from exc
    return outputs
