"""Personal qualifications, decisions and their individual paths."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from app.domain.workbench.resource_history import Strict

Basis = Literal[
    "installation", "registration", "decision", "formal", "read", "platform"
]


class GrantFilters(Strict):
    view: Literal["active", "resources", "tasks", "inactive", "unverified", "all"] = (
        "active"
    )
    asset_id: UUID | None = None
    version: str | None = Field(None, min_length=1, max_length=80)
    grant_id: UUID | None = None
    basis: Basis | None = None
    term: str = Field("", max_length=160)
    task_id: UUID | None = None
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    limit: int = Field(default=25, ge=1, le=100, strict=True)
    cursor: str | None = Field(None, max_length=220, min_length=1)

    @model_validator(mode="after")
    def bounds(self):
        if self.since and self.until and self.since >= self.until:
            raise ValueError("Invalid date range")
        return self


class GrantPath(Strict):
    state: str
    asset_id: UUID | None = None
    name: str
    account: str | None = None
    version: str | None = None
    entry: str | None = None
    effect: str | None = None
    purpose: str | None = None
    destination: str | None = None
    fields: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    step: str | None = None
    context: str | None = None
    expires_at: datetime | None = None
    changed_at: datetime | None = None
    delegated: bool = False
    verified_zero: bool = False


class Grant(Strict):
    grant_id: UUID
    basis: Basis
    revision: str
    reference: str | None = None
    task_id: UUID | None = None
    session_id: UUID | None = None
    decided_at: datetime | None = None
    expires_at: datetime | None = None
    paths: list[GrantPath] = Field(min_length=1)


class GrantGap(Strict):
    # Match a step by its original identity, even when two paths have the same title.
    context: str | None = Field(default=None, exclude=True)
    name: str
    state: str
    account: str | None = None
    task_id: UUID | None = None
    asset_id: UUID | None = None


class Grants(Strict):
    checked_at: datetime
    matched: int
    unverified: int
    gaps: list[GrantGap]
    items: list[Grant]
    cursor: str | None = None
