"""Public issue responses contain no original prompt, attachment or account data."""

import re
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


Category = Literal["decision", "progress", "receipt"]
Reason = Literal["shift", "expertise", "availability"]
Queue = Literal["available", "mine"]


class Acknowledgement(Strict):
    issue_id: UUID
    category: Category
    claimed: bool
    received_at: datetime


class Overview(Strict):
    issue_id: UUID
    category: Category
    revision: int
    received_at: datetime
    due_at: datetime | None
    queue: Queue


class Cursor(Strict):
    issue_id: UUID
    due_at: datetime | None


class Page(Strict):
    items: list[Overview]
    cursor: Cursor | None


class Claim(Strict):
    operation_id: UUID
    revision: int = Field(strict=True, ge=1)


class Handover(Claim):
    assignment_id: UUID
    target: UUID
    reason: Reason


class Change(Strict):
    operation_id: UUID
    revision: int


class Peer(Strict):
    actor_id: UUID
    name: str


class History(Strict):
    action: Literal[
        "report",
        "claim",
        "handover",
        "revoked",
        "expired",
        "conflict",
        "ask",
        "withdraw",
        "answer",
        "finding",
        "close",
    ]
    revision: int
    at: datetime


Piece = Literal["status", "receipt"]
Decision = Literal["ask", "withdraw", "finding", "close"]


def _plain_note(value: str) -> str:
    # User-written explanations only. Never accept pasted paths, credentials,
    # opaque IDs, addresses, URLs or structured payloads as status fragments.
    value = value.strip()
    if not value or re.search(
        r"(?i)://|[/\\@=]|\b(?:bearer|password|token|cookie|secret|api[ _-]?key)\b|凭据|密码|密钥|口令|[0-9]{7,}|[a-zA-Z0-9_-]{28,}|[\x00-\x1f<>]",
        value,
    ):
        raise ValueError("Provide a short explanation without private data")
    return value


Note = Annotated[str, Field(min_length=1, max_length=360), AfterValidator(_plain_note)]


class ReportedAttempt(Strict):
    """The reporter chose this opening event. The task can have moved on."""

    number: int = Field(ge=1, strict=True)
    opened_at: datetime
    member: Literal["original", "separate"] | None
    isolation: Literal["verified", "unverified"] | None
    comparison: Literal["different", "same", "unverified", "model_changed"] | None
    operation: (
        Literal[
            "awaiting_approval",
            "pending_dispatch",
            "not_dispatched",
            "dispatching",
            "succeeded",
            "failed",
            "declined",
            "cancelled",
            "expired",
            "unknown",
        ]
        | None
    )


class ReportedFile(Strict):
    """Only the original host outcome and the result of comparing content ids."""

    target: Literal["sandbox", "attempt"]
    outcome: Literal["completed", "failed", "declined"]
    versions: Literal["created", "deleted", "changed", "unverified"]


ApprovalDecision = Literal[
    "pending", "approved", "declined", "expired", "cancelled", "unverified"
]


class ApprovalStatus(Strict):
    """Status only. Never return the task inputs, remote targets or decision token."""

    kind: Literal["business", "codex", "unverified"]
    requested_at: datetime
    decision: ApprovalDecision
    decided_at: datetime | None
    started_at: datetime | None
    sent_at: datetime | None
    result: Literal[
        "unverified",
        "waiting",
        "unsent",
        "in_flight",
        "completed",
        "failed",
        "declined",
        "unknown",
    ]
    received_at: datetime | None
    access: Literal[
        "unverified", "recorded", "expired", "changed", "withdrawn", "ended", "paused"
    ]
    withdrawn_at: datetime | None


class ApprovalCheck(Strict):
    checked_at: datetime
    items: list[ApprovalStatus]


class ExecutionSummary(Strict):
    """A fixed, non-identifying projection reviewed by the reporter."""

    approvals: list[ApprovalStatus] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    selected: ReportedAttempt | None = None
    file: ReportedFile | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    duty: Literal[
        "program",
        "interactor",
        "planner",
        "executor",
        "reviewer",
        "synthesizer",
        "coordinator",
    ]
    phase: Literal["blind", "comparison", "review", "revision"] | None
    definition_version: str | None = Field(
        pattern=r"^[0-9]+(?:[.][0-9]+)*$", max_length=24
    )
    role_version: str | None = Field(pattern=r"^[0-9]+(?:[.][0-9]+)*$", max_length=24)
    model: Literal["matched", "different", "conflict", "unknown", "not_required"]
    family: Literal["verified", "unknown", "not_required"]
    operations: Literal["reported", "unknown"]
    debit: Literal["reported", "unknown"]


class OriginalReport(Strict):
    operation_id: UUID
    category: Category
    explanation: Note | None = None
    include_execution: bool = Field(default=False, strict=True)
    snapshot: str = Field(pattern="^[a-f0-9]{64}$")


class Snapshot(Strict):
    execution: ExecutionSummary | None = None
    status: str
    observed_at: datetime | None
    snapshot: str
    items: list[Acknowledgement]


class Disposition(Claim):
    assignment_id: UUID
    action: Decision
    message: Note
    next_step: Note
    basis_revision: int = Field(ge=1, strict=True)
    evidence_id: UUID | None = None
    piece: Piece | None = None

    @model_validator(mode="after")
    def validate_target(self):
        if (self.action == "withdraw") != (self.evidence_id is not None) or (
            self.action != "ask" and self.piece
        ):
            raise ValueError("Specify only the requested evidence")
        return self


class Reply(Claim):
    evidence_id: UUID
    message: Note
    piece: Piece | None = None
    unavailable: bool = False

    @model_validator(mode="after")
    def validate_piece(self):
        if self.piece and self.unavailable:
            raise ValueError("Unavailable replies cannot include evidence")
        return self


class Feedback(Strict):
    revision: int
    action: Literal["ask", "answer", "withdraw", "finding", "close"]
    at: datetime
    evidence_id: UUID | None
    message: str | None
    next_step: str | None
    piece: Piece | None
    fragment: dict[str, str] | None
    unavailable: bool
    restricted: bool


class ReportList(Strict):
    items: list[Acknowledgement]
    after: UUID | None


class ReturnToWork(Strict):
    session_id: UUID
    project_id: UUID | None
    kind: Literal["chat", "work", "expert"]
    task_id: UUID | None
    request_id: UUID | None


class Progress(Strict):
    origin: ReturnToWork | None
    issue_id: UUID
    revision: int
    closed: bool
    available: bool
    pending: UUID | None
    preview: dict[str, str] | None
    feedback: list[Feedback]


ContinuationState = Literal[
    "unverified",
    "returned",
    "started",
    "cancelled",
    "stopping",
    "check",
    "queued",
    "claimed",
    "version_hold",
    "project_hold",
    "device_hold",
    "task_closed",
    "changed",
    "awaiting",
    "attempt",
    "paused",
    "pending",
]
DefinitionStatus = Literal[
    "original", "retained", "compatible", "unavailable", "unknown"
]


class CommandClaim(Strict):
    ordinal: int
    claimed_at: datetime
    dispatch_started_at: datetime | None
    closed_at: datetime | None
    recovered_at: datetime | None = None
    state: Literal[
        "claimed", "dispatching", "requeued", "confirmed", "cancelled", "check"
    ]
    changed_generation: bool | None


class ClaimHistory(Strict):
    acknowledgement: Literal["received", "unknown", "ambiguous"]
    items: list[CommandClaim]
    before: int | None


class ContinuationCheck(Strict):
    """Current limited conclusion, never a dispatch or recovery permit."""

    checked_at: datetime
    state: ContinuationState
    definition: DefinitionStatus = "unknown"
    claims: ClaimHistory | None = None


class Inspection(Strict):
    approval_check: ApprovalCheck | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    continuation: ContinuationCheck | None = None
    execution: ExecutionSummary | None = None
    summary: Overview
    assignment_id: UUID
    valid_until: datetime
    task_id: UUID | None
    step_index: int | None
    turn_request_id: UUID | None
    source_session: UUID | None
    facts: dict[str, str]
    explanations: list[str]
    feedback: list[Feedback]
    pending: UUID | None
    closed: bool
    attempt_id: UUID | None
    observed_state: str
    task_revision: int | None
    observed_at: datetime
    history: list[History]
