"""Public issue responses contain no original prompt, attachment or account data."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


Category = Literal["decision", "progress", "receipt"]
Reason = Literal["shift", "expertise", "availability"]
Queue = Literal["available", "mine"]


class Report(Strict):
    operation_id: UUID
    task_revision: int = Field(strict=True, ge=0)
    category: Category


class Acknowledgement(Strict):
    issue_id: UUID
    category: Category
    claimed: bool
    received_at: datetime


class Reports(Strict):
    task_revision: int
    items: list[Acknowledgement]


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
    action: Literal["report", "claim", "handover", "revoked", "expired", "conflict"]
    at: datetime


class Inspection(Strict):
    summary: Overview
    assignment_id: UUID
    valid_until: datetime
    task_id: UUID
    step_index: int
    attempt_id: UUID | None
    observed_state: str
    task_revision: int
    observed_at: datetime
    history: list[History]
