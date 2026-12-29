"""Read the original question, operation choice and continuation as separate records."""

from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.domain.workbench.operation_needs import (
    MissingOperation,
    OperationDecision,
    OperationOption,
)
from app.domain.workbench.service_functions import FunctionRevision

if TYPE_CHECKING:
    from app.application.workbench.tool_invocation import ToolInvocation


class OriginalQuestion(BaseModel):
    model_config = ConfigDict(frozen=True)
    request_id: str
    question: str | None
    session_revision: int
    assignment: dict[str, Any] | None
    parent: str | None
    latest: bool
    preparing: bool
    resources: dict[str, Any] | None

    @property
    def temporary(self) -> bool:
        return (self.resources or {}).get("mode") == "only"


class PendingNeed(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: UUID
    session_id: UUID
    owner_actor_id: UUID


class NeedEntry(PendingNeed):
    request_id: str
    session_revision: int
    thread_id: str
    turn_id: str
    scope_id: str
    raised_at: datetime
    demand: dict[str, Any]
    named_ids: list[str] | None
    state: str
    blocked_reason: str | None
    decision_id: UUID | None
    decision_digest: str | None
    selected_revision: int | None
    choice: dict[str, Any] | None
    continuation_id: str | None


class OperationRequests(Protocol):
    async def register_need(
        self,
        owner: str,
        session: dict[str, Any],
        question: OriginalQuestion,
        scope: str,
        invocation: "ToolInvocation",
        revision: FunctionRevision,
        demand: MissingOperation,
        targets: list[str] | None,
        fingerprint: str,
    ) -> UUID | None: ...
    async def decided_need(
        self, owner: str, request_id: str
    ) -> dict[str, Any] | None: ...
    async def choose_need(
        self,
        row: NeedEntry,
        body: OperationDecision,
        fingerprint: str,
        *,
        choice: OperationOption | None = None,
        revision: int | None = None,
    ) -> NeedEntry: ...

    async def need_question(
        self, owner: str, sid: str, request_id: str | None = None
    ) -> OriginalQuestion | None: ...
    async def operation_need(
        self, owner: str, sid: str, need_id: str | UUID, *, lock: bool = False
    ) -> NeedEntry: ...
    async def operation_needs(self, owner: str, sid: str) -> list[NeedEntry]: ...
    async def waiting_needs(self, held: set[str]) -> list[PendingNeed]: ...
    async def continuation_hold(self, row: NeedEntry) -> str | None: ...
    async def continuation_calls(self, row: NeedEntry, turn: str) -> list[UUID]: ...
    async def finish_waiting(
        self, row: NeedEntry, *, reason: str | None = None, request: str | None = None
    ) -> None: ...
