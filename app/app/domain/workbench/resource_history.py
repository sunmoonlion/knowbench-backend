"""An owner's resource history and personal display choices."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.domain.workbench.billing_receipt import BillingReceipt
from app.domain.workbench.capability_contract import ConnectorApproval
from app.domain.workbench.program_drafts import DraftTarget


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UsageFilters(Strict):
    term: str = Field(default="", max_length=160)
    resource: Literal["mcp", "skill", "program"] | None = None
    mode: Literal["codex", "direct"] | None = None
    scene: Literal["expert", "work", "chat", "trial"] | None = None
    status: (
        Literal[
            "pending",
            "running",
            "succeeded",
            "failed",
            "blocked",
            "cancelled",
            "unknown",
            "read",
            "used",
        ]
        | None
    ) = None
    asset_id: UUID | None = None
    version: str | None = Field(None, min_length=1, max_length=80)
    account: str | None = Field(None, min_length=1, max_length=128)
    method_id: UUID | None = None
    step: str | None = Field(None, min_length=1, max_length=256)
    purpose: str | None = Field(None, min_length=1, max_length=160)
    record_id: UUID | None = None
    skill_read_id: UUID | None = None
    task_id: UUID | None = None
    approval_id: UUID | None = None
    decision_id: UUID | None = None
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    visibility: Literal["shown", "hidden", "all"] = "shown"
    group: Literal["time", "task"] = "time"
    limit: int = Field(default=25, ge=1, le=100, strict=True)
    cursor: str | None = Field(None, max_length=640, min_length=1)
    as_of: AwareDatetime | None = None

    @model_validator(mode="after")
    def bounds(self):
        if self.since and self.until and self.since >= self.until:
            raise ValueError("Invalid time range")
        return self


class VisibilityChoice(Strict):
    operation_id: UUID
    hidden: bool = Field(strict=True)
    revision: int = Field(ge=0, strict=True, lt=2**63 - 1)


class VisibilityReceipt(VisibilityChoice):
    record_id: UUID
    decided_at: datetime


class UsageItem(Strict):
    record_id: UUID
    session_id: UUID
    task_id: UUID | None
    attempt_id: UUID | None
    at: datetime
    scene: str
    resource: str
    mode: str
    name: str | None
    action: str
    account: str | None
    asset_id: UUID | None
    version: str | None
    status: str
    method_id: str | None
    step: str | None
    amount: str | None
    currency: str | None
    fee: Literal["confirmed", "task", "unconfirmed"]
    hidden: bool
    revision: int
    group_size: int


class UsagePage(Strict):
    items: list[UsageItem]
    cursor: str | None
    as_of: datetime
    total: int
    groups: int
    matched: int
    visible: int


class UsageDetail(UsageItem):
    draft: DraftTarget | None = Field(default=None, exclude_if=lambda v: v is None)
    trial_id: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    skill_read_id: UUID | None
    approval: ConnectorApproval | None
    read_withdrawn: bool
    project_id: UUID | None
    environment_id: UUID | None
    control: str | None
    model: str | None
    role: str | None
    turn_id: str | None
    duration_ms: int | None
    purpose: str | None
    effect: str | None
    evidence: str | None
    reference: dict | None
    approval_id: UUID | None
    decision_id: UUID | None
    authorization_id: UUID | None
    authorization_revision: int | None
    authority: str
    decision: str
    current: str
    native: Literal["not_applicable", "allowed_once", "unknown"]
    native_permission_id: UUID | None
    cost_receipts: list[UUID]
    billing_receipts: list[BillingReceipt]
    billing_pending: bool
    pending_script_currency: Literal["CNY", "USD"] | None
    provider_fee: Literal["no_increment", "unverified"] | None
    input_count: int | None
    output_count: int | None
    delivery: str | None
    cancel_pending: bool
    reason: str | None
