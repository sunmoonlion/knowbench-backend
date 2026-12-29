"""MCP admission is scoped by verified service and account, not display labels."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal
from urllib.parse import urlsplit

from app.domain.workbench.capabilities import CapabilityError, digest

UPSTREAM_BUSY = "upstream_capacity"


def queue_control(call: dict[str, Any]) -> Literal["cancel_wait", "task"] | None:
    if (
        call.get("status") != "pending_dispatch"
        or call.get("receipt_problem") != UPSTREAM_BUSY
    ):
        return None
    if call.get("task_id"):
        return "task"
    if call.get("interaction_id") and call.get("connection_id"):
        return "cancel_wait"
    return None


class Reservation(StrEnum):
    OCCUPIED = "occupied"
    CLAIMED = "claimed"
    OBSOLETE = "obsolete"


@dataclass(frozen=True)
class Upstream:
    connection: str
    provider: str
    account: str

    @classmethod
    def from_connection(cls, connection: dict[str, Any], owner: str) -> "Upstream":
        detail = connection["detail"]
        host = urlsplit(detail["url"]).hostname
        if not host:
            raise CapabilityError("The selected connection has no upstream host")
        provider = digest(host.rstrip(".").lower())
        auth = detail.get("auth")
        subject = (
            (detail.get("oauth") or {}).get("account_id")
            if auth == "oauth"
            else detail.get("bearer_subject")
        )
        # Connections without a verified remote identity share the owner's allowance.
        account = digest([provider, auth, subject] if subject else [provider, owner])
        return cls(str(connection["id"]), provider, account)


# Total limits across all API and Runner replicas. The work id is the original
# budget root when present, otherwise the task or conversation.
@dataclass(frozen=True)
class UpstreamBudget:
    total: int = 12
    provider: int = 4
    owner: int = 3
    account: int = 2
    connection: int = 1
    work: int = 1


BUDGET = UpstreamBudget()
LEASE_SECONDS = 100
CALL_SECONDS = 70
