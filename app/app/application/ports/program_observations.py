"""The original scoped report, read without executing the reported program."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.application.dto.runtime_issue import ReportedProgram
from app.domain.workbench.formal_method_admission_generated import FormalMethodSource
from app.domain.workbench.formal_method_generated import MethodRef
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.registry_sources import RegisteredSource
from app.domain.workbench.script_contract_generated import ProgramImage


class AssignedIssue(BaseModel):
    model_config = ConfigDict(frozen=True, from_attributes=True)
    id: UUID
    owner_id: UUID
    assignee: UUID | None
    closed_at: datetime | None
    assignment_id: UUID | None
    revision: int


@dataclass(frozen=True)
class MethodUse:
    root: MethodRef
    leaf: MethodRef
    temporary: bool


@dataclass(frozen=True)
class ProgramObservation:
    actor: UUID
    owner: UUID
    target: ProgramTarget
    image: ProgramImage | None
    scope: dict[str, str]
    receipt: ReportedProgram
    source: RegisteredSource | FormalMethodSource
    method: MethodUse | None
