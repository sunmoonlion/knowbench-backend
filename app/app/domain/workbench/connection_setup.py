"""Owner-only connection receipts. Never return a credential or a request fingerprint."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from app.domain.workbench.capabilities import Strict


class ConnectionResult(Strict):
    operation_id: UUID
    service_id: UUID | None
    service_revision: int | None
    service_name: str
    connection_name: str
    auth: Literal["bearer", "none", "oauth"]
    provider_id: str | None
    expires_at: datetime | None
    requested: list[str] | None
    granted: list[str] | None
    revocation: Literal["none", "manual", "confirmed"]
    target_id: UUID | None
    target_revision: int | None
    handoff_id: UUID | None
    status: Literal[
        "checking",
        "authorizing",
        "exchanging",
        "granted",
        "expired",
        "cancelled",
        "denied",
        "external_unconfirmed",
        "discovering",
        "unknown",
        "connected",
        "incomplete",
        "rejected",
        "different_account",
        "changed",
        "unavailable",
    ]
    connection_id: UUID | None
    revision: int | None
    discovery_id: UUID | None
    started_at: datetime
    finished_at: datetime | None


class ConnectionResults(Strict):
    items: list[ConnectionResult]
    before: UUID | None
