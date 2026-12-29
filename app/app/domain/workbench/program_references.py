"""Owner-visible headings and links. These records confer no usage rights."""

from typing import Literal
from uuid import UUID

from pydantic import Field

from app.domain.workbench.formal_method_admission_generated import (
    ProgramDraftInventory,
    ProgramDraftLink,
)
from app.domain.workbench.formal_method_generated import Strict
from app.domain.workbench.program_controls import ProgramTarget


class DraftReferences(ProgramTarget):
    items: tuple[ProgramDraftLink, ...] = Field(max_length=12)
    after: UUID | None


class DraftReport(DraftReferences):
    inventory: ProgramDraftInventory


class ProgramUse(Strict):
    entry: str | None
    purpose: str
    trigger: str | None


class _ReferenceFields(Strict):
    skill_uses: tuple[ProgramUse, ...] = ()
    kind: Literal["tool", "expert", "skill", "session"]
    id: UUID
    title: str
    version: str | None
    via: str | None
    via_version: str | None
    via_kind: Literal["tool", "expert", "skill"] | None
    via_id: UUID | None
    session_kind: Literal["chat", "work"] | None
    program_scope: Literal["turn", "session"] | None
    project_id: UUID | None


class StoredReference(_ReferenceFields):
    current_skill: bool


class ProgramReference(_ReferenceFields):
    defaults: tuple[Literal["chat", "work"], ...] = ()


class ProgramReferences(ProgramTarget):
    items: list[ProgramReference] = Field(max_length=12)
    presets: tuple[Literal["chat", "work"], ...]
    total: int
    page: int
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
