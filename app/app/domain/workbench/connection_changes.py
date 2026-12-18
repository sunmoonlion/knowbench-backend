"""A preview is bound to one actor, one connection and its current effects."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field

from app.domain.workbench.capabilities import Strict
from app.domain.workbench.mcp_refresh import AffectedSession

Change = Literal["pause", "resume", "disconnect"]


class Impact(Strict):
    chat: int
    work: int
    sessions: int
    tasks: int
    approvals: int
    in_flight: int
    unknown: int
    read_grants: int
    listing: bool


class ConnectionPreview(Strict):
    connection_id: UUID
    revision: int
    action: Change
    basis: str
    impact: Impact
    affected: list[AffectedSession]


class ConnectionChange(Strict):
    action: Change
    revision: int = Field(strict=True, ge=1)
    basis: str = Field(pattern="^[a-f0-9]{64}$")
    operation_id: UUID


class ConnectionReceipt(Strict):
    connection_id: UUID
    operation_id: UUID
    revision: int
    publication_revision: int | None
    action: Change
    impact: Impact
    status: Literal[
        "checking",
        "active",
        "disabled",
        "disconnected",
        "reauth_required",
        "stale",
        "incomplete",
        "unknown",
    ]
    external: Literal["none", "self", "unconfirmed", "revoked"]
    discovery_id: UUID | None
    started_at: datetime
    finished_at: datetime | None
