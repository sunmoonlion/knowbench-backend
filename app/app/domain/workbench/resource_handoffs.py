"""Maintenance is voluntary. A return never applies a new choice or authorizes a turn."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.workbench.resource_history import Strict
from app.domain.workbench.resource_permissions import Key

Kind = Literal["mcp", "skill"]


class HandoffRequest(Strict):
    operation_id: UUID
    kind: Kind
    session_id: UUID | None = None
    need_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    selection_revision: int | None = Field(default=None, ge=0, strict=True)
    task_id: UUID | None = None
    request_id: Key | None = None
    request_revision: Key | None = None

    @model_validator(mode="after")
    def origin(self):
        if self.need_id and (self.task_id or self.kind != "mcp"):
            raise ValueError(
                "A missing operation belongs to a conversation MCP connection"
            )
        if self.task_id:
            if (
                self.session_id
                or self.selection_revision is not None
                or bool(self.request_id) != bool(self.request_revision)
            ):
                raise ValueError("Expect one task or its exact resource request")
        elif (
            not self.session_id
            or self.selection_revision is None
            or self.request_id
            or self.request_revision
        ):
            raise ValueError("Expect a conversation and its original selection")
        return self


class HandoffChoice(Strict):
    asset_id: UUID
    revision: int = Field(ge=1, strict=True)


class ReturnLocation(Strict):
    need_id: UUID | None
    task_id: UUID | None
    session_id: UUID
    project_id: UUID | None
    commission_id: UUID | None
    request_id: Key | None


class HandoffReceipt(Strict):
    authorization_id: UUID | None
    reference: UUID
    kind: Kind
    expires_at: datetime
    source: Literal["current", "changed", "closed", "expired", "unavailable"]
    location: ReturnLocation | None
    status: Literal["open", "authorizing", "cancelled", "unknown", "completed"]
    result_revision: int
    asset_id: UUID | None
    asset_revision: int | None
