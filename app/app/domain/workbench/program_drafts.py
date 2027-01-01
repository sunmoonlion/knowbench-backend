"""A private editor snapshot can be incomplete. Only validated programs can run."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, StrictBool, field_validator, model_validator

from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.formal_method_generated import Digest, Strict
from app.domain.workbench.json_document import parse_document
from app.domain.workbench.method_capabilities import ProgramCaller
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.registry_sources import (
    ProgramContract,
    RegisteredSource,
    SourceDraft,
)
from app.domain.workbench.resource_catalog import Assignment, ResourceAffiliation


class DraftTarget(Strict):
    draft_id: UUID
    revision: int = Field(strict=True, ge=1, le=2147483647)
    stamp: str = Field(pattern=r"^[a-f0-9]{64}$")
    digest: Digest

    def pin(self):
        return DraftTarget(
            draft_id=self.draft_id,
            revision=self.revision,
            stamp=self.stamp,
            digest=self.digest,
        )


class DraftSource(DraftTarget):
    """Private trial metadata, never a registration or an execution payload."""

    kind: Literal["script"]
    name: str
    program_contract: ProgramContract
    origin: ProgramTarget | None


class CandidateReview(Strict):
    source: DraftSource
    baseline: bool


ProgramSource = RegisteredSource | DraftSource


class IncompleteProgram(WorkbenchError):
    code = "invalid_request"
    http_status = 422


EditableDetail = Literal[
    "name",
    "purpose",
    "input_schema",
    "output_schema",
    "entrypoint_path",
    "python_version",
    "dependencies",
]
Filename = Annotated[str, Field(max_length=200, pattern=r"^[^/\\:\x00-\x1f\x7f]+$")]


class CandidateText(Strict):
    filename: Filename | None
    content: str = Field(max_length=262144, repr=False)

    @field_validator("content")
    @classmethod
    def source_text(cls, value):
        if "\x00" in value or len(value.encode()) > 262144:
            raise ValueError("Expected UTF-8 text within the editor limit")
        return value


class DraftBinding(Strict):
    field: str = Field(max_length=128)
    target: str = Field(max_length=100)


class DraftEntry(Strict):
    classification: ResourceAffiliation | None = Field(
        default=None, exclude_if=lambda v: v is None
    )


class DraftFile(DraftEntry):
    kind: Literal["script_file"]


class DraftCli(DraftEntry):
    kind: Literal["cli"]
    input_mode: Literal["options", "file", "stdin"]
    bindings: list[DraftBinding] = Field(max_length=100)
    file_option: str | None = Field(max_length=80)
    result: Literal["result_file", "json_stdout"]


class DraftFunction(DraftEntry):
    kind: Literal["function"]
    name: str = Field(max_length=100)
    bindings: list[DraftBinding] = Field(max_length=100)
    result_field: str | None = Field(max_length=128)


Launch = Annotated[DraftFile | DraftCli | DraftFunction, Field(discriminator="kind")]


class ProgramFields(CandidateText):
    caller_limit: ProgramCaller | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    # Launch choices are always made by the author, never inferred on save.
    launch: Launch
    alternatives: tuple[Launch, ...] = Field(
        default=(), max_length=15, exclude_if=lambda rows: not rows
    )
    manual: list[EditableDetail] = Field(max_length=7)
    name: str = Field(max_length=200)
    purpose: str = Field(max_length=1000)
    input_schema: str = Field(max_length=65536)
    output_schema: str = Field(max_length=65536)
    entrypoint_path: str = Field(max_length=200)
    python_version: str = Field(max_length=64)
    dependencies: str = Field(max_length=16384)

    @field_validator("manual")
    @classmethod
    def edited_fields(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("Each field must have one origin")
        return value

    @field_validator(
        "name",
        "purpose",
        "input_schema",
        "output_schema",
        "entrypoint_path",
        "python_version",
        "dependencies",
    )
    @classmethod
    def valid_text(cls, value):
        return cls.source_text(value)

    def _entrypoint(self, launch: Launch):
        data = launch.model_dump(exclude={"classification"})
        if launch.kind != "script_file":
            bindings = {row.field: row.target for row in launch.bindings}
            if len(bindings) != len(launch.bindings):
                raise ValueError("Duplicate field mapping")
            data["bindings"] = bindings
        return dict(data, path=self.entrypoint_path)

    def program(self) -> SourceDraft:
        try:
            return SourceDraft.model_validate(
                dict(
                    kind="script",
                    name=self.name,
                    content=self.content,
                    program_contract=dict(
                        caller_limit=self.caller_limit,
                        purpose=self.purpose,
                        input_schema=parse_document(self.input_schema),
                        output_schema=parse_document(self.output_schema),
                        entrypoint=self._entrypoint(self.launch),
                        alternatives=[
                            self._entrypoint(entry) for entry in self.alternatives
                        ],
                        environment=dict(
                            runtime="python",
                            version=self.python_version,
                            dependencies=[
                                p.strip()
                                for p in self.dependencies.splitlines()
                                if p.strip()
                            ],
                        ),
                    ),
                )
            )
        except (ValueError, RecursionError, OverflowError) as exc:
            raise IncompleteProgram(
                "Check program content, interface and environment"
            ) from exc


class DraftHead(ProgramTarget):
    removed: StrictBool


class DraftEdit(Strict):
    revision: int = Field(ge=0, le=2147483646, strict=True)
    origin: ProgramTarget | None
    # Only an actual comparison contributes to the immutable trial stamp.
    compared: DraftHead | None = Field(default=None, exclude_if=lambda v: v is None)
    fields: ProgramFields

    @model_validator(mode="after")
    def later_version(self):
        if self.compared and (
            self.revision == 0
            or not self.origin
            or self.compared.source_id != self.origin.source_id
            or self.compared.version <= self.origin.version
        ):
            raise ValueError("Compare a later version of this draft's program")
        return self


class DraftDecision(Strict):
    revision: int = Field(ge=1, le=2147483647, strict=True)
    stamp: str = Field(pattern=r"^[0-9a-f]{64}$")
    action: Literal["register", "discard"]
    operation_id: UUID


class WorkshopAdoption(Strict):
    """Identity of the trial and binding confirmed by the author in KnowLab."""

    trial_id: UUID
    entry: str = Field(min_length=1, max_length=200)
    digest: Digest
    tool_revision: int = Field(strict=True, ge=0, le=2147483647)
    binding_digest: Digest


class ProgramDraft(Strict):
    draft_id: UUID
    revision: int
    stamp: str
    updated_at: AwareDatetime
    origin: ProgramTarget | None
    latest: DraftHead | None
    compared: DraftHead | None
    fields: ProgramFields | None
    operation_id: UUID | None
    saved: RegisteredSource | None
    classifications: dict[str, Assignment] = Field(
        default_factory=dict, exclude_if=lambda tags: not tags
    )

    @property
    def reviewed(self) -> DraftHead | None:
        if self.compared or not self.origin:
            return self.compared
        return DraftHead(**self.origin.model_dump(), removed=False)


class DraftSummary(Strict):
    draft_id: UUID
    revision: int
    updated_at: AwareDatetime
    name: str
    origin_version: int | None


class DraftPage(Strict):
    items: list[DraftSummary]
    more: bool
