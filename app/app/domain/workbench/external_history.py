"""Owner-only evidence for retired external delegations. No remote identifier is input."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field

from app.domain.workbench.capabilities import Strict, digest

IN_FLIGHT = frozenset(
    {
        "TASK_STATE_SUBMITTED",
        "TASK_STATE_WORKING",
        "TASK_STATE_INPUT_REQUIRED",
        "TASK_STATE_AUTH_REQUIRED",
    }
)
EXTERNAL_STATES = IN_FLIGHT | {
    "TASK_STATE_COMPLETED",
    "TASK_STATE_FAILED",
    "TASK_STATE_CANCELED",
    "TASK_STATE_REJECTED",
}


class HistoryCursor(Strict):
    at: datetime
    id: UUID


class HistoricalAccount(Strict):
    id: UUID
    revision: int
    name: str
    service: str
    account: str
    scopes: list[str]
    status: str
    activity: datetime
    bindings: int
    calls: int


class HistoricalAccounts(Strict):
    accounts: list[HistoricalAccount]
    next: HistoryCursor | None


class ReceiptAction(Strict):
    session_id: UUID
    revision: int = Field(ge=1)
    snapshot: str = Field(pattern=r"^[a-f0-9]{64}$")
    action: Literal["check", "cancel"]


class HistoricalSubmission(Strict):
    id: UUID
    project_id: UUID | None
    work_visible: bool
    session_id: UUID
    task_id: UUID | None
    submitted_at: datetime
    original_status: str
    remote_id: str | None
    remote_state: str | None
    latest_action: Literal["check", "cancel"] | None
    latest_status: Literal["unknown", "checking", "confirmed"] | None
    cancel_requested: bool
    snapshot: str
    can_check: bool
    can_cancel: bool


class HistoricalSubmissions(Strict):
    submissions: list[HistoricalSubmission]
    next: HistoryCursor | None


def original_receipt(call):
    evidence = (call["detail"].get("result") or {}).get("structuredContent")
    if (
        call["status"] == "succeeded"
        and isinstance(evidence, dict)
        and evidence.get("submission_call_id") == call["id"]
        and isinstance(evidence.get("id"), str)
        and evidence["id"].isprintable()
        and 0 < len(evidence["id"]) <= 512
    ):
        return evidence["id"], evidence.get("state")
    return None, None


def matches_submission(asset, call):
    intent = call["detail"]
    service = asset["detail"]["url"]
    return (
        call["status"] in ("dispatching", "unknown", "succeeded")
        and call["connection_id"] == call["source_asset_id"] == asset["id"]
        and intent.get("revision") == asset["revision"]
        and intent.get("account_label") == asset["detail"]["account_label"]
        and call["registration_id"] == digest(["a2a", service, "a2a_submit_task"])
        and call["registration_digest"] == digest(intent.get("tool"))
        and intent.get("tool", {}).get("name") == "a2a_submit_task"
        and intent.get("operation", {}).get("data_transfer", {}).get("destination")
        == service
    )
