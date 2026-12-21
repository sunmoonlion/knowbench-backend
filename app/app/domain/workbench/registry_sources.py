"""User-authored registry entries. Loading a revision does not dispatch it."""

import hashlib
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.formal_method_generated import Digest, Strict
from app.domain.workbench.method_capabilities import (
    ProgramCaller,
    ProgramPin,
    program_entry_key,
)
from app.domain.workbench.script_contract_generated import (
    PinnedDependencies,
    ProgramEntrypoint,
    RequestedPython,
    pinned_dependencies,
    program_baseline,
)
from app.domain.workbench.tool_schema import check_contract_document, schema_validator

SourceKind = Literal["script", "instruction"]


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
    # Unrestricted contracts bind both callers. A restriction is part of the
    # immutable contract digest, never a preference on the program as a whole.
    caller_limit: ProgramCaller | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    purpose: str = Field(min_length=1, max_length=1000)
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    entrypoint: ProgramEntrypoint
    alternatives: tuple[ProgramEntrypoint, ...] = Field(
        default=(), max_length=15, exclude_if=lambda rows: not rows
    )
    environment: ProgramEnvironment

    def entries(self) -> dict[str, ProgramEntrypoint]:
        """One implementation file. A path alone is never a multi-entry selection."""
        result = {}
        for entry in (self.entrypoint, *self.alternatives):
            key = program_entry_key(
                entry.model_dump(), multiple=bool(self.alternatives)
            )
            if entry.path != self.entrypoint.path or key in result:
                raise ValueError(
                    "Expected distinct entries in the same implementation file"
                )
            result[key] = entry
        return result

    def resolve_entry(self, key: str | None) -> ProgramEntrypoint:
        if key is None and not self.alternatives:
            return self.entrypoint
        entry = self.entries().get(key) if key else None
        if not entry:
            raise ValueError("Select an available program entry")
        return entry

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
        for entry in self.entries().values():
            self._check_mapping(entry)
        check_contract_document(self.model_dump())
        return self

    def _check_mapping(self, entry: ProgramEntrypoint):
        if entry.kind == "function" or (
            entry.kind == "cli" and entry.input_mode == "options"
        ):
            properties = self.input_schema.get("properties", {})
            if self.input_schema.get("patternProperties") or set(properties) != set(
                entry.bindings
            ):
                raise ValueError("Map every input field exactly once")
            if entry.kind == "cli" and any(
                not isinstance(spec, dict)
                or spec.get("type") not in ("string", "integer", "number", "boolean")
                for spec in properties.values()
            ):
                raise ValueError("Structured inputs require a JSON file or stdin")
            if (
                entry.kind == "function"
                and entry.result_field is not None
                and set(self.output_schema.get("properties", {}))
                != {entry.result_field}
            ):
                raise ValueError("Map the return value to the single output field")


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

    def program_pin(self) -> ProgramPin:
        if self.kind != "script" or self.program_contract is None:
            raise CapabilityError("This version cannot be selected as a program")
        return ProgramPin(
            source_id=self.source_id,
            version=self.version,
            digest=self.digest,
            contract_digest="sha256:"
            + digest(self.program_contract.model_dump(mode="json")),
        )

    def release_digest(self) -> str:
        """Bind the public name, executable bytes and complete interface together."""
        return "sha256:" + digest(
            [self.name, self.program_pin().model_dump(mode="json")]
        )


class PlatformPublication(Strict):
    """Trusted operator input. No customer identity, entitlement or grant."""

    source_id: UUID
    version: int = Field(strict=True, ge=1, le=2147483647)
    draft: SourceDraft

    def metadata(self) -> RegisteredSource:
        return RegisteredSource(
            source_id=self.source_id,
            version=self.version,
            kind=self.draft.kind,
            name=self.draft.name,
            digest=self.draft.content_digest(),
            program_contract=self.draft.program_contract,
        )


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
