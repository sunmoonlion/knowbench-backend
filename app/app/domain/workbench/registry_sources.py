"""User-authored registry entries. Loading a revision does not dispatch it."""

import hashlib
import re
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Literal
from uuid import UUID

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import Field, field_validator

from app.domain.workbench.formal_method_generated import Digest, Strict

SourceKind = Literal["script", "instruction"]


class ProgramEntrypoint(Strict):
    kind: Literal["script_file"]
    path: str = Field(min_length=1, max_length=200)

    @field_validator("path")
    @classmethod
    def package_relative_path(cls, value):
        from app.domain.workbench.script_contract_generated import package_path

        if PurePosixPath(package_path(value)).suffix != ".py":
            raise ValueError("A Python program requires a .py entrypoint")
        return value


def dependency_key(item: str) -> str:
    return re.sub(r"[-_.]+", "-", item.partition("==")[0]).lower()


class ProgramEnvironment(Strict):
    runtime: Literal["python"]
    version: str = Field(pattern=r"^3\.(?:1[0-9]|[0-9])(?:\.[0-9]+)?$")
    dependencies: list[str] = Field(default_factory=list, max_length=64)

    @field_validator("dependencies")
    @classmethod
    def pinned_dependencies(cls, values):
        names = {dependency_key(item) for item in values}
        if len(values) != len(names) or any(
            not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}==[A-Za-z0-9][A-Za-z0-9.+_-]{0,79}",
                item,
            )
            for item in values
        ):
            raise ValueError("Dependencies must be unique and pinned with ==")
        return values


def _local_json_schema(value: dict[str, Any]) -> dict[str, Any]:
    def check(node):
        if isinstance(node, dict):
            if "$ref" in node or "$dynamicRef" in node:
                raise ValueError("Program schemas cannot load external references")
            for child in node.values():
                check(child)
        elif isinstance(node, list):
            for child in node:
                check(child)

    check(value)
    try:
        Draft202012Validator.check_schema(value)
    except SchemaError as exc:
        raise ValueError("Program schema is invalid") from exc
    if value.get("type") != "object" or value.get("additionalProperties") is not False:
        raise ValueError("Program interfaces must be closed object schemas")
    return value


class ProgramContract(Strict):
    purpose: str = Field(min_length=1, max_length=1000)
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    entrypoint: ProgramEntrypoint
    environment: ProgramEnvironment

    @field_validator("purpose")
    @classmethod
    def valid_purpose(cls, value):
        if not value.strip() or "\x00" in value:
            raise ValueError("Program purpose must be nonempty text")
        return value.strip()

    @field_validator("input_schema", "output_schema")
    @classmethod
    def valid_schema(cls, value):
        return _local_json_schema(value)


class SourceDraft(Strict):
    kind: Literal["script"]
    name: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=262144)
    program_contract: ProgramContract

    @field_validator("name", "content")
    @classmethod
    def valid_text(cls, value):
        if not value.strip() or "\x00" in value or len(value.encode("utf-8")) > 262144:
            raise ValueError("Expected nonempty UTF-8 text up to 256 KiB")
        return value

    def content_digest(self):
        return "sha256:" + hashlib.sha256(self.content.encode("utf-8")).hexdigest()


class RegisteredSource(Strict):
    source_id: UUID
    version: int
    kind: SourceKind
    name: str
    digest: Digest
    program_contract: ProgramContract | None = None


class SourceRevision(RegisteredSource):
    content: str

    @classmethod
    def from_row(cls, row):
        from app.domain.workbench.capabilities import CapabilityError

        value = cls.model_validate({k: row[k] for k in cls.model_fields})
        if (
            "sha256:" + hashlib.sha256(value.content.encode("utf-8")).hexdigest()
            != value.digest
        ):
            raise CapabilityError(
                "Registered source content differs from its pinned digest"
            )
        return value


class ProgramEnvironmentRequestCommand(Strict):
    operation_id: UUID
    source_id: UUID
    version: int = Field(strict=True, ge=1, le=2147483647)
    digest: Digest


EnvironmentState = Literal[
    "pending",
    "reviewing",
    "preparing",
    "verification",
    "ready",
    "unavailable",
    "disabled",
    "stopped",
]


class ProgramEnvironmentRequest(Strict):
    request_id: UUID
    source_id: UUID
    version: int
    digest: Digest
    environment: ProgramEnvironment
    state: EnvironmentState
    public_reason: str | None
    revision: int
    submitted_at: datetime
    updated_at: datetime


class ProgramEnvironmentStatus(Strict):
    supported: bool
    request: ProgramEnvironmentRequest | None
