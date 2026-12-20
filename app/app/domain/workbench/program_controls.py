"""Independent controls for immutable programs and shared cloud revisions."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from app.domain.workbench.formal_method_generated import Digest, Strict
from app.domain.workbench.registry_sources import RegisteredSource

Action = Literal["disable", "resume", "withdraw", "delete"]
DeletionBlock = Literal[
    "drafts",
    "frozen",
    "trials",
    "tasks",
    "calls",
    "unsettled",
    "requests",
    "retention",
    "unverified",
]
ProgramIntervention = Literal["suspend", "reopen"]
EnvironmentIntervention = Literal["suspend_environment", "reopen_environment"]
Intervention = ProgramIntervention | EnvironmentIntervention
State = Literal["active", "disabled", "withdrawn", "deleting", "deleted"]
RESULT: dict[Action | Intervention, State] = {
    "disable": "disabled",
    "resume": "active",
    "withdraw": "withdrawn",
    "delete": "deleting",
    "suspend": "disabled",
    "reopen": "active",
    "suspend_environment": "disabled",
    "reopen_environment": "active",
}


class ProgramListing(RegisteredSource):
    state: State
    unread: bool


class ProgramTarget(Strict):
    source_id: UUID
    version: int = Field(strict=True, ge=1, le=2147483647)
    digest: Digest


class ProgramImpact(Strict):
    frozen: int
    guaranteed: int
    tasks: int
    calls: int
    unsettled: int
    requests: int
    unverified: bool


class EnvironmentTarget(Strict):
    scope: Literal["cloud"]
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class IncidentGrant(Strict):
    actor_id: UUID
    issue_id: UUID
    call_id: UUID
    expires_at: AwareDatetime


class InterventionGrant(IncidentGrant):
    target: ProgramTarget
    action: ProgramIntervention


class EnvironmentGrant(IncidentGrant):
    target: EnvironmentTarget
    action: EnvironmentIntervention


class VersionDecision(ProgramTarget):
    revision: int = Field(strict=True, ge=0, le=2147483646)
    operation_id: UUID
    impact_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProgramChange(VersionDecision):
    action: Action


class PlatformChange(VersionDecision):
    action: ProgramIntervention


class ProgramReceipt(ProgramTarget):
    revision: int
    operation_id: UUID
    action: Action | Intervention
    state: State
    changed_at: datetime


class ProgramControl(ProgramTarget):
    skill_editions: int = Field(ge=0)
    state: State
    suspended: bool
    environment_suspended: bool
    revision: int
    allowed: list[Action]
    deletion_blocks: list[DeletionBlock]
    impact: ProgramImpact
    impact_digest: str
    latest: ProgramReceipt | None
    unread: bool
