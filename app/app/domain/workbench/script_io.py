"""Shared arguments and typed result files for isolated scripts."""

import base64
import hashlib
import json
from typing import Literal

from pydantic import StrictBool

from app.domain.workbench.formal_method_execution_generated import bounded_json
from app.domain.workbench.script_contract_generated import (
    CapturedOutput,
    InputFile,
    ReceivedInput,
    ScriptEvidence,
    ScriptResult,
    inputs_fingerprint,
)


def unique_output_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Ambiguous duplicate output field")
    return obj


def argument_bytes(arguments: dict) -> bytes:
    bounded_json(arguments)
    return json.dumps(
        arguments,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


def arguments_file(arguments: dict) -> dict:
    raw = argument_bytes(arguments)
    return {
        "path": "arguments.json",
        "data_base64": base64.b64encode(raw).decode("ascii"),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def input_manifest(files: list[dict]) -> list[dict]:
    """Metadata for an approved transfer. Do not retain any source bytes."""
    return [
        ReceivedInput.expected(InputFile.model_validate(f)).model_dump() for f in files
    ]


def _expected_inputs(arguments, originals):
    return [
        ReceivedInput.expected(InputFile.model_validate(arguments_file(arguments))),
        *(o.expected() for o in originals),
    ]


def validate_manifest(arguments, originals):
    from app.domain.workbench.capabilities import CapabilityError

    try:
        files = _expected_inputs(arguments, originals)
        if len({f.name.casefold() for f in files}) != len(files):
            raise ValueError("Ambiguous file names")
        inputs_fingerprint(files)
    except ValueError:
        raise CapabilityError("Invalid original names or total input size") from None


def program_input_receipt(
    receipt: dict, arguments: dict, originals=()
) -> list[ReceivedInput]:
    """Match the receiver's independent evidence to every approved byte sequence."""
    files = receipt.get("received_inputs")
    if not isinstance(files, list) or len(files) != 1 + len(originals):
        raise OutputError("delivery", "Unconfirmed program input files")
    actual = [ReceivedInput.model_validate(item) for item in files]
    expected = _expected_inputs(arguments, originals)
    if inputs_fingerprint(actual) != inputs_fingerprint(expected):
        raise OutputError("delivery", "Input receipt differs from approved files")
    return actual


ProgramFailure = Literal[
    "environment",
    "entry",
    "exit",
    "timeout",
    "missing",
    "incomplete",
    "encoding",
    "format",
    "schema",
    "delivery",
]


class OutputError(ValueError):
    def __init__(self, reason: ProgramFailure, message: str):
        super().__init__(message)
        self.reason: ProgramFailure = reason


class _ArchivedEvidence(ScriptEvidence):
    """Persisted calls before stream separation. Never accepted on worker routes."""

    output_truncated: StrictBool


def script_outputs(receipt: dict, *, stdout_delivery=False, archived=False) -> dict:
    """Only the script's complete result file supplies typed outputs."""
    data = {k: v for k, v in receipt.items() if k != "isError"}
    if archived and "output_truncated" in data:
        result = _ArchivedEvidence.model_validate(data)
        if stdout_delivery and result.output_truncated:
            raise OutputError(
                "incomplete", "Cannot verify the original stdout delivery"
            )
    else:
        # Historical output can still be read. A live result always needs the
        # worker's own evidence of the files placed in its input directory.
        result = (
            CapturedOutput
            if archived and "received_inputs" not in data
            else ScriptResult
        ).model_validate(data)
        if result.function_error == "entry":
            raise OutputError("entry", "Function or argument mapping unavailable")
        if result.function_error == "return":
            raise OutputError(
                "format", "Function did not return the declared JSON value"
            )
    if result.timed_out:
        raise OutputError("timeout", "Program exceeded its execution limit")
    if result.exit_code != 0:
        raise OutputError("exit", "Program did not exit successfully")
    if stdout_delivery and isinstance(result, CapturedOutput):
        if result.capture.stdout == "invalid_encoding":
            raise OutputError("encoding", "Program stdout is not UTF-8")
        if result.capture.stdout != "complete":
            raise OutputError("incomplete", "Incomplete stdout delivery")
    artifacts = [item for item in result.artifacts if item.path == "result.json"]
    if result.artifact_error or len(artifacts) > 1:
        raise OutputError("incomplete", "Expected exactly one complete result.json")
    if not artifacts:
        raise OutputError("missing", "Program did not deliver result.json")
    raw = base64.b64decode(artifacts[0].data_base64, validate=True)
    if not raw.strip():
        raise OutputError("missing", "Program delivered an empty response")
    if len(raw) > 64000:
        raise OutputError("incomplete", "Script result exceeds the formal output limit")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_output_object)
        bounded_json(value)
    except UnicodeError as exc:
        raise OutputError("encoding", "Script output is not valid UTF-8") from exc
    except (ValueError, RecursionError) as exc:
        raise OutputError("format", "Expected a single valid JSON result") from exc
    if not isinstance(value, dict):
        raise OutputError("format", "Formal script outputs must be a JSON object")
    return value
