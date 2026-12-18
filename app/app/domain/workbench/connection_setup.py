"""Owner-only connection receipts. Never return a credential or a request fingerprint."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from app.domain.workbench.capabilities import Strict


class ConnectionResult(Strict):
    operation_id: UUID
    service_id: UUID
    service_revision: int
    service_name: str
    connection_name: str
    auth: Literal["bearer", "none"]
    target_id: UUID | None
    target_revision: int | None
    handoff_id: UUID | None
    status: Literal[
        "checking",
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
