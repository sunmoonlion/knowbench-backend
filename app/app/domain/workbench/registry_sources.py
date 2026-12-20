"""User-authored registry entries. Loading a revision does not dispatch it."""

import hashlib
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.formal_method_generated import Digest, Strict
from app.domain.workbench.script_contract_generated import (
    PinnedDependencies,
    RequestedPython,
    package_path,
    pinned_dependencies,
    program_baseline,
)
from app.domain.workbench.tool_schema import check_contract_document, schema_validator

SourceKind = Literal["script", "instruction"]


class ProgramEntrypoint(Strict):
    kind: Literal["script_file"]
    path: str = Field(min_length=1, max_length=200)

    @field_validator("path")
    @classmethod
    def package_relative_path(cls, value):
        if PurePosixPath(package_path(value)).suffix != ".py":
            raise ValueError("A Python program requires a .py entrypoint")
        return value


class ProgramEnvironment(Strict):
    runtime: Literal["python"]
    version: RequestedPython
    dependencies: PinnedDependencies = Field(default_factory=list)

    @field_validator("dependencies")
    @classmethod
    def check_dependencies(cls, values):
        pinned_dependencies(values)
        return values

    def is_baseline(self) -> bool:
        return self.model_dump() == program_baseline().model_dump()

    def canonical_requirements(self) -> dict:
        """Normalize package names for deduplication only. Preserve the author's pins."""
        return {
            **self.model_dump(mode="json"),
            "dependencies": pinned_dependencies(self.dependencies),
        }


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
        if (
            value.get("type") != "object"
            or value.get("additionalProperties") is not False
        ):
            raise ValueError("Program interfaces must be closed object schemas")
        try:
            schema_validator(value, program=True)
        except CapabilityError as exc:
            raise ValueError(str(exc)) from exc
        return value

    @model_validator(mode="after")
    def storable(self):
        check_contract_document(self.model_dump())
        return self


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


class SelectEnvironment(ProgramEnvironmentRequestCommand):
    request_id: UUID
    request_revision: int = Field(strict=True, ge=1, le=2147483647)
    latest_version: int = Field(strict=True, ge=1, le=2147483646)
    latest_digest: Digest
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class EnvironmentChoice(Strict):
    resolved: ProgramEnvironment
    fingerprint: str
    latest_version: int
    latest_digest: Digest
    changed: list[
        Literal[
            "name",
            "content",
            "purpose",
            "entrypoint",
            "input_schema",
            "output_schema",
            "environment",
        ]
    ]
    selected_version: int | None
    available: bool
    suspended: bool


class ProgramEnvironmentStatus(Strict):
    supported: bool
    request: ProgramEnvironmentRequest | None
    choice: EnvironmentChoice | None
