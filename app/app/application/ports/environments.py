"""Only the fields used to assign, prepare or attest an environment."""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.application.dto import environment_review as dto
from app.domain.security import Principal
from app.domain.workbench.script_contract_generated import (
    ProgramImage,
    ScriptContainerMeter,
    ScriptNotStarted,
)

type CurrentStaff = Callable[[], Awaitable[Principal]]
type Record = dict[str, Any]


class BuildJob(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: UUID
    scope: str
    base_revision: str
    requirements: Record
    requirements_digest: str
    state: str | None
    revision: int | None
    check_id: UUID | None
    image: Record | None
    reason: str | None
    submitted_at: datetime | None
    completed_at: datetime | None


class BuildCheck(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: UUID
    actor_id: UUID
    operation_id: UUID
    preparation_id: UUID
    state: str
    revision: int
    challenge: str = Field(repr=False)
    evidence: Record | None = Field(repr=False)
    grant_digest: str
    executor_digest: str
    image: Record
    reason: str | None
    submitted_at: datetime
    completed_at: datetime | None

    @property
    def check_id(self) -> UUID:
        return self.id


class BuildStore(Protocol):
    def transaction(self) -> AbstractAsyncContextManager[object]: ...
    async def jobs(self, digests: list[str]) -> list[BuildJob]: ...
    async def lock_job(
        self, job: UUID, requirements_digest: str
    ) -> BuildJob | None: ...
    async def receipt(
        self, actor: UUID, operation: UUID, *, lock: bool = False
    ) -> BuildCheck | None: ...
    async def reserve(
        self,
        actor: UUID,
        body: dto.Check,
        job: BuildJob,
        image: ProgramImage,
        executor: str,
        challenge: str,
    ) -> BuildCheck: ...
    async def due(self, executor: str) -> BuildCheck | None: ...
    async def measured(
        self, run: UUID, evidence: dict[str, object], reason: str | None
    ) -> BuildCheck | None: ...
    async def finish(
        self, check: BuildCheck, *, not_created: str | None = None
    ) -> None: ...
    async def defer(self, run: UUID, seconds: int) -> None: ...


class CheckExecutor(Protocol):
    @property
    def url(self) -> str: ...
    async def prepare(self, owner: str, run: str, body: Record) -> Record: ...
    async def start(self, owner: str, run: str, body: Record) -> object: ...
    async def status(self, owner: str, run: str) -> Record: ...
    async def container_meter(
        self, owner: str, run: str
    ) -> ScriptContainerMeter | ScriptNotStarted: ...
    async def cancel(self, owner: str, run: str) -> None: ...


class ReviewRequest(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: UUID
    revision: int
    state: str
    reviewer: UUID | None
    environment: Record
    preparation_id: UUID | None
    public_reason: str | None
    submitted_at: datetime
    owner_actor_id: UUID
    issuer: str
    organization: str | None
    subject: str
    check_id: UUID | None
    image: Record | None
    completed_at: datetime | None
    base_revision: str | None
    requirements: Record | None
    requirements_digest: str | None


type Independent = Callable[[ReviewRequest, Principal, str], Awaitable[UUID]]


class ReviewStore(Protocol):
    def transaction(self) -> AbstractAsyncContextManager[object]: ...
    async def page(
        self,
        who: UUID,
        *,
        manager: bool,
        queue: dto.Queue,
        search: str,
        cursor: dto.Cursor | None,
        since: datetime | None,
        until: datetime | None,
        limit: int,
    ) -> list[ReviewRequest]: ...
    async def current_rows(self, who: UUID, ids: list[UUID]) -> list[ReviewRequest]: ...
    async def get(
        self, who: UUID, request: UUID, *, lock: bool = False
    ) -> ReviewRequest | None: ...
    async def receipt(
        self, who: UUID, operation: UUID, *, lock: bool = False
    ) -> Record | None: ...
    async def prepare(self, requirements: Record) -> tuple[UUID, UUID | None]: ...
    async def record(
        self,
        row: ReviewRequest,
        *,
        who: UUID,
        role: str,
        body: dto.Review | dto.Transfer,
        proof: str,
        reviewer: UUID | None,
        state: str,
        reason: str | None,
        job: UUID | None,
        check: UUID,
        recipient: UUID | None,
    ) -> Record | None: ...


class ReviewSessions(Protocol):
    async def candidates(
        self, row: ReviewRequest, staff: Principal, check: Independent
    ) -> list[Record]: ...
