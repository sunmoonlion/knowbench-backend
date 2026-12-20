"""Owner and platform decisions concern one immutable program version."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from app.domain.workbench.formal_method_generated import Digest, Strict
from app.domain.workbench.registry_sources import RegisteredSource

Action = Literal["disable", "resume", "withdraw"]
Intervention = Literal["suspend", "reopen"]
State = Literal["active", "disabled", "withdrawn"]
RESULT: dict[Action | Intervention, State] = {
    "disable": "disabled",
    "resume": "active",
    "withdraw": "withdrawn",
    "suspend": "disabled",
    "reopen": "active",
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


class InterventionGrant(Strict):
    actor_id: UUID
    issue_id: UUID
    call_id: UUID
    target: ProgramTarget
    action: Intervention
    expires_at: AwareDatetime


class VersionDecision(ProgramTarget):
    revision: int = Field(strict=True, ge=0, le=2147483646)
    operation_id: UUID
    impact_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProgramChange(VersionDecision):
    action: Action


class PlatformChange(VersionDecision):
    action: Intervention


class ProgramReceipt(ProgramTarget):
    revision: int
    operation_id: UUID
    action: Action | Intervention
    state: State
    changed_at: datetime


class ProgramControl(ProgramTarget):
    state: State
    suspended: bool
    revision: int
    allowed: list[Action]
    impact: ProgramImpact
    impact_digest: str
    latest: ProgramReceipt | None
    unread: bool
