"""A resource return locates a receipt. It never authorizes re-execution."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from app.domain.workbench.resource_grants import Grant
from app.domain.workbench.resource_history import Strict, UsageDetail


class ResourceTarget(Strict):
    basis: Literal["usage", "decision", "formal", "read"]
    target_id: UUID
    task_id: UUID
    session_id: UUID
    attempt_id: UUID | None = None


class ResourceLocation(ResourceTarget):
    reference: UUID
    actor_id: UUID
    project_id: UUID
    commission_id: UUID
    expires_at: datetime


class ResourceReturn(ResourceLocation):
    checked_at: datetime
    usage: UsageDetail | None
    grant: Grant | None
    state: str
    closed: bool
    deliveries: list[str]
