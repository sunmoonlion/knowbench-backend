"""Shared arguments and typed result files for isolated scripts."""

import base64
import hashlib
import json

from app.domain.workbench.formal_method_execution_generated import bounded_json
from app.domain.workbench.script_contract_generated import ScriptResult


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


def script_outputs(receipt: dict) -> dict:
    """Only the script's complete result file supplies typed outputs."""

    result = ScriptResult.model_validate(
        {k: v for k, v in receipt.items() if k != "isError"}
    )
    artifacts = [item for item in result.artifacts if item.path == "result.json"]
    if (
        result.exit_code != 0
        or result.timed_out
        or result.artifact_error
        or len(artifacts) != 1
    ):
        raise ValueError(
            "A successful script must return exactly one complete result.json"
        )
    raw = base64.b64decode(artifacts[0].data_base64, validate=True)
    if len(raw) > 64000:
        raise ValueError("Script result exceeds the formal output limit")

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_output_object)
        bounded_json(value)
    except RecursionError as exc:
        raise ValueError("Script output exceeds the JSON nesting limit") from exc
    if not isinstance(value, dict):
        raise ValueError("Formal script outputs must be a JSON object")
    return value
