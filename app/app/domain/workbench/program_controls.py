"""Independent controls for immutable programs and shared cloud revisions."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from app.domain.workbench.capabilities import digest as fingerprint
from app.domain.workbench.formal_method_generated import Digest, Strict
from app.domain.workbench.registry_sources import RegisteredSource
from app.domain.workbench.resource_catalog import Unit

Action = Literal["disable", "resume", "withdraw", "delete"]
DeletionBlock = Literal[
    "drafts",
    "workshop",
    "program_choices",
    "skill_editions",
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


class PlatformAccess(Strict):
    entry_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        exclude_if=lambda value: value is None,
    )
    reference: bool
    trial: bool
    expires_at: AwareDatetime


class ProgramListing(RegisteredSource):
    units: dict[str, Unit]
    access: Literal["owner"] | PlatformAccess
    state: State
    unread: bool
    recommended: bool
    recommendation_basis: str | None = Field(pattern=r"^[0-9a-f]{64}$")


class ProgramControlRecord(Strict):
    """Internal snapshot under the version lock. Never return its contract as a receipt."""

    control_revision: int
    withdrawn_at: AwareDatetime | None
    disabled_at: AwareDatetime | None
    suspended_at: AwareDatetime | None
    deletion_id: UUID | None
    state: State
    owner_disabled_at: AwareDatetime | None
    environment_suspended_at: AwareDatetime | None
    program_contract: dict[str, object] | None
    name: str
    verified: bool | None


class ProgramTarget(Strict):
    source_id: UUID
    version: int = Field(strict=True, ge=1, le=2147483647)
    digest: Digest


def recommendation_basis(owner, target, head, control_revision, generation):
    return fingerprint(
        [
            str(owner),
            str(target.source_id),
            target.version,
            target.digest,
            head,
            control_revision,
            generation,
        ]
    )


class Recommendation(ProgramTarget):
    operation_id: UUID
    recommend: bool = Field(strict=True)
    basis: str = Field(pattern=r"^[0-9a-f]{64}$")


class RecommendationReceipt(Recommendation):
    generation: int = Field(ge=1)
    decided_at: AwareDatetime


class ProgramImpact(Strict):
    frozen: int
    guaranteed: int
    tasks: int
    calls: int
    unsettled: int
    requests: int
    unverified: bool


class ProgramUses(Strict):
    """References captured by the author. A missing count is never zero."""

    workshop: int | None = Field(ge=0)
    drafts: int = Field(ge=0)
    trials: int = Field(ge=0)
    retention: int = Field(ge=0)
    skill_editions: int = Field(ge=0)
    experts: int | None = Field(ge=0)
    sessions: int | None = Field(ge=0)
    discovery: tuple[Literal["chat", "work"], ...]
    presets: tuple[Literal["chat", "work"], ...] | None = None
    registration: Literal["active", "disabled", "withdrawn", "unavailable"]


class OwnerImpact(ProgramImpact):
    # Decisions are immutable. Earlier decisions did not record reference counts.
    uses: ProgramUses | None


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
    impact: OwnerImpact | None


class ProgramControl(ProgramTarget):
    state: State
    suspended: bool
    environment_suspended: bool
    revision: int
    allowed: list[Action]
    deletion_blocks: list[DeletionBlock]
    impact: OwnerImpact
    impact_digest: str
    latest: ProgramReceipt | None
    unread: bool
