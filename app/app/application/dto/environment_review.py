"""Staff views contain only public runtime requirements and review evidence."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.workbench.registry_sources import EnvironmentState, ProgramEnvironment

Queue = Literal["pending", "preparing", "verification", "closed"]
Action = Literal["claim", "transfer", "prepare", "decline"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Command(Strict):
    operation_id: UUID
    revision: int = Field(strict=True, ge=1, le=2147483647)


class Claim(Command):
    action: Literal["claim"]


class Transfer(Command):
    action: Literal["transfer"]
    target: UUID


class Prepare(Command):
    action: Literal["prepare"]


class Decline(Command):
    action: Literal["decline"]
    public_reason: str = Field(
        min_length=1, max_length=1000, pattern=r"^[^\x00-\x08\x0b-\x1f\x7f]+$"
    )


Review = Annotated[Claim | Prepare | Decline, Field(discriminator="action")]


class Receipt(Strict):
    request_id: UUID
    operation_id: UUID
    revision: int
    action: Action


class Candidate(Strict):
    actor_id: UUID
    name: str


class Item(Strict):
    request_id: UUID
    revision: int
    state: EnvironmentState
    submitted_at: datetime
    environment: ProgramEnvironment
    public_reason: str | None
    mine: bool
    preparation_id: UUID | None
    actions: list[Action]


class Cursor(Strict):
    request_id: UUID
    submitted_at: datetime


class Page(Strict):
    items: list[Item]
    cursor: Cursor | None
    baseline: ProgramEnvironment
