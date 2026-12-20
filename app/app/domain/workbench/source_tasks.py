"""Owner-approved, immutable workbench tasks for standalone source revisions."""

import base64
import hashlib
import json
import re
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import Field, ValidationError, field_validator

from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.formal_method_execution_generated import (
    bounded_json,
)
from app.domain.workbench.formal_method_generated import Digest, Strict
from app.domain.workbench.registry_sources import ProgramEnvironment, RegisteredSource
from app.domain.workbench.script_contract_generated import (
    ScriptEnvironment,
    ScriptExecution,
)
from app.domain.workbench.skill_execution import method_script_outputs

PACK_SOURCE = "registry-source"


def supports_program_environment(environment: ProgramEnvironment) -> bool:
    """Describe environments the current isolated executor can actually run."""
    try:
        ScriptEnvironment.model_validate(environment.model_dump())
    except ValidationError:
        return False
    return True


class SourceTaskInput(Strict):
    source_id: UUID
    version: int = Field(ge=1, le=2147483647, strict=True)
    digest: Digest
    arguments: dict[str, Any]
    budget_limit: Decimal = Field(gt=0, max_digits=12, decimal_places=6)

    @field_validator("arguments")
    @classmethod
    def bounded_arguments(cls, value):
        bounded_json(value)
        return value


class SourceTaskConfirmation(SourceTaskInput):
    approval_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    idempotency_key: str = Field(min_length=8, max_length=128)


class SourceTask(Strict):
    runtime_contract: Literal["knowbench/registry-source-task/v1"] = (
        "knowbench/registry-source-task/v1"
    )
    source: RegisteredSource
    arguments: dict[str, Any]
    budget_limit: Decimal
    quote: dict[str, Any]
    owner: UUID
    session_id: UUID

    @property
    def version(self):
        return str(self.source.version)

    def approved_input(self) -> dict:
        return {
            "source": self.source.model_dump(mode="json"),
            "approval_digest": self.task_columns()["pack_digest"],
        }

    def script_intent(self, approval_digest: str) -> dict:
        return {
            "execution_kind": "registry_script",
            "script_quote": self.quote,
            "source": self.source.model_dump(mode="json"),
            "approval_digest": approval_digest,
        }

    def task_columns(self):
        document = self.model_dump(mode="json")
        return {
            "pack_source": PACK_SOURCE,
            "pack_snapshot": document,
            "pack_digest": digest(document),
        }

    @classmethod
    def load(cls, task):
        if (
            task["pack_source"] != PACK_SOURCE
            or digest(task["pack_snapshot"]) != task["pack_digest"]
        ):
            raise CapabilityError("Registered source task snapshot changed")
        try:
            snap = cls.model_validate(task["pack_snapshot"])
        except ValidationError as exc:
            raise CapabilityError("Invalid registered source task") from exc
        if str(snap.owner) != str(task["owner_actor_id"]) or str(
            snap.session_id
        ) != str(task["session_id"]):
            raise CapabilityError("Source task belongs to another owner or session")
        return snap


def script_input(source, content, arguments):
    if source.program_contract is None:
        raise ValueError("Program contract is unavailable")
    if source.program_contract.entrypoint.kind != "script_file":
        raise ValueError("This execution environment does not support the entrypoint")
    environment = source.program_contract.environment
    if not supports_program_environment(environment):
        raise ValueError(
            "The isolated executor cannot provide this program environment"
        )
    entry = source.program_contract.entrypoint.path
    Draft202012Validator(
        source.program_contract.input_schema, format_checker=FormatChecker()
    ).validate(arguments)

    def file(path, raw):
        return {
            "path": path,
            "data_base64": base64.b64encode(raw).decode("ascii"),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }

    values = json.dumps(
        arguments, ensure_ascii=False, sort_keys=True, allow_nan=False
    ).encode()
    return ScriptExecution.model_validate(
        {
            "path": entry,
            "environment": environment.model_dump(mode="json"),
            "files": [file(entry, content.encode())],
            "inputs": [file("arguments.json", values)],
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
    actual_version = actual.get("version")
    if (
        actual.get("runtime") != expected.runtime
        or not isinstance(actual_version, str)
        or not re.fullmatch(r"3\.[0-9]+\.[0-9]+", actual_version)
        or actual_version.rsplit(".", 1)[0] != expected.version
        or actual.get("dependencies") != expected.dependencies
        or actual.get("fingerprint") != program_environment_fingerprint(expected)
    ):
        raise ValueError(
            "Execution receipt does not match the pinned program environment"
        )


def program_outputs(receipt: dict, source: RegisteredSource) -> dict:
    """Validate the same evidence before publishing a call and delivering its output."""
    if source.program_contract is None:
        raise ValueError("Program contract is unavailable")
    validate_program_environment(receipt, source)
    outputs = method_script_outputs(receipt)
    Draft202012Validator(
        source.program_contract.output_schema, format_checker=FormatChecker()
    ).validate(outputs)
    return outputs
