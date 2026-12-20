"""A private editor snapshot can be incomplete. Only a validated version can run."""

import json
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, field_validator

from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.formal_method_generated import Strict
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.registry_sources import RegisteredSource, SourceDraft


class IncompleteProgram(WorkbenchError):
    code = "invalid_request"
    http_status = 422


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate interface field")
    return fields


class ProgramFields(Strict):
    name: str = Field(max_length=200)
    content: str = Field(max_length=262144)
    purpose: str = Field(max_length=1000)
    input_schema: str = Field(max_length=65536)
    output_schema: str = Field(max_length=65536)
    entrypoint_path: str = Field(max_length=200)
    python_version: str = Field(max_length=64)
    dependencies: str = Field(max_length=16384)

    @field_validator("*")
    @classmethod
    def valid_text(cls, value):
        if "\x00" in value or len(value.encode()) > 262144:
            raise ValueError("Expected UTF-8 text within the editor limit")
        return value

    def program(self) -> SourceDraft:
        try:
            return SourceDraft.model_validate(
                dict(
                    kind="script",
                    name=self.name,
                    content=self.content,
                    program_contract=dict(
                        purpose=self.purpose,
                        input_schema=json.loads(
                            self.input_schema, object_pairs_hook=_unique
                        ),
                        output_schema=json.loads(
                            self.output_schema, object_pairs_hook=_unique
                        ),
                        entrypoint=dict(kind="script_file", path=self.entrypoint_path),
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


class DraftEdit(Strict):
    revision: int = Field(ge=0, le=2147483646, strict=True)
    origin: ProgramTarget | None
    fields: ProgramFields


class DraftDecision(Strict):
    revision: int = Field(ge=1, le=2147483647, strict=True)
    stamp: str = Field(pattern=r"^[0-9a-f]{64}$")
    action: Literal["register", "discard"]
    operation_id: UUID


class ProgramDraft(Strict):
    draft_id: UUID
    revision: int
    stamp: str
    updated_at: AwareDatetime
    origin: ProgramTarget | None
    latest: ProgramTarget | None
    fields: ProgramFields | None
    operation_id: UUID | None
    saved: RegisteredSource | None


class DraftSummary(Strict):
    draft_id: UUID
    revision: int
    updated_at: AwareDatetime
    name: str
    origin_version: int | None


class DraftPage(Strict):
    items: list[DraftSummary]
    more: bool
