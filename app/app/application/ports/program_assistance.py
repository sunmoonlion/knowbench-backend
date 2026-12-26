from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel

from app.domain.workbench.program_assistance import AssistanceApproval, AssistanceQuote


class SavedExplanation(BaseModel):
    draft_id: UUID
    operation_id: UUID
    task_id: UUID | None
    stamp: str
    revision: int
    first_line: int
    last_line: int
    offer: dict[str, Any]
    expires_at: datetime
    withdrawn_at: datetime | None
    expired: bool


class ProposalDecision(BaseModel):
    decision_id: UUID
    request_digest: str
    applied_revision: int | None


class ProgramAssistanceStore(Protocol):
    async def lock_program_operation(
        self, owner: str, operation: UUID | str
    ) -> None: ...
    async def program_request(
        self,
        owner: str,
        draft: UUID,
        *,
        operation: UUID | None = None,
        basis: str | None = None,
        before: UUID | None = None,
    ) -> dict[str, Any] | None: ...
    async def program_decision(
        self, owner: str, draft: UUID, task_id: UUID
    ) -> ProposalDecision | None: ...
    async def record_program_choice(
        self,
        owner: str,
        draft: UUID,
        task_id: UUID,
        decision: UUID,
        request_digest: str,
        revision: int | None,
    ) -> None: ...
    async def explanation_permission(
        self,
        owner: str,
        *,
        operation: UUID | None = None,
        draft: UUID | None = None,
        revision: int | None = None,
    ) -> SavedExplanation | None: ...
    async def explanation_started(
        self, owner: str, draft: UUID, revision: int
    ) -> bool: ...
    async def permit_explanation(
        self,
        owner: str,
        draft: UUID,
        approval: AssistanceApproval,
        offer: AssistanceQuote,
    ) -> None: ...
    async def use_explanation(
        self, owner: str, draft: UUID, operation: UUID, task: str
    ) -> None: ...
    async def withdraw_explanation(
        self, owner: str, draft: UUID, operation: UUID
    ) -> None: ...
