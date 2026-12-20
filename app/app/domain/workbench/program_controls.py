"""An owner's decision concerns one immutable program version."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field

from app.domain.workbench.formal_method_generated import Digest, Strict
from app.domain.workbench.registry_sources import RegisteredSource

Action = Literal["disable", "resume", "withdraw"]
State = Literal["active", "disabled", "withdrawn"]
RESULT: dict[Action, State] = {
    "disable": "disabled",
    "resume": "active",
    "withdraw": "withdrawn",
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


class ProgramChange(ProgramTarget):
    revision: int = Field(strict=True, ge=0, le=2147483646)
    operation_id: UUID
    action: Action
    impact_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProgramReceipt(ProgramTarget):
    revision: int
    operation_id: UUID
    action: Action
    state: State
    changed_at: datetime


class ProgramControl(ProgramTarget):
    state: State
    revision: int
    allowed: list[Action]
    impact: ProgramImpact
    impact_digest: str
    latest: ProgramReceipt | None
    unread: bool
