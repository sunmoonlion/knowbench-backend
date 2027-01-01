"""Exact personal program choices. Neither a default nor a pick grants execution."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, Field

from app.domain.workbench.method_capabilities import ProgramPin, Requirement


class ConversationVersion(ProgramPin):
    entry_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        exclude_if=lambda value: value is None,
    )
    control_revision: int = Field(strict=True, ge=0)


class ProgramPick(ConversationVersion):
    scope: Literal["turn", "session"]

    def pin(self):
        return ConversationVersion.model_validate(self.model_dump(exclude={"scope"}))


def _unique(rows):
    if len({r.source_id for r in rows}) != len(rows):
        raise ValueError("Choose only one version of each program per conversation")
    return rows


ProgramPicks = Annotated[
    tuple[ProgramPick, ...], Field(max_length=20), AfterValidator(_unique)
]
Versions = Annotated[
    tuple[ConversationVersion, ...], Field(max_length=20), AfterValidator(_unique)
]


class ProgramDefaults(Requirement):
    chat: Versions
    work: Versions


class SaveProgramDefaults(ProgramDefaults):
    revision: int = Field(strict=True, ge=0)
    operation_id: UUID


class ProgramDefaultReceipt(Requirement):
    operation_id: UUID
    revision: int = Field(ge=1)
    choices: ProgramDefaults
    saved_at: AwareDatetime


class ProgramSummary(Requirement):
    suggested: bool = Field(default=False, exclude_if=lambda value: not value)
    entries: tuple[str, ...] = Field(
        default=(), max_length=16, exclude_if=lambda rows: not rows
    )
    pin: ConversationVersion
    name: str
    purpose: str
    entry: Literal["script_file", "cli", "function"]
    status: Literal[
        "active", "disabled", "withdrawn", "deleted", "changed", "unavailable"
    ]


class ProgramSearch(Requirement):
    items: tuple[ProgramSummary, ...] = Field(max_length=12)
    more: bool


class ReviewedDefaults(Requirement):
    revision: int
    chat: tuple[ProgramSummary, ...]
    work: tuple[ProgramSummary, ...]


class ReviewedPick(ProgramSummary):
    scope: Literal["turn", "session"]
