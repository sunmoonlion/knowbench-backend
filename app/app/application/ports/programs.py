from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from app.domain.workbench.program_controls import (
    ProgramReceipt,
    ProgramTarget,
    Recommendation,
)
from app.domain.workbench.program_drafts import (
    DraftDecision,
    DraftEdit,
    DraftHead,
    DraftTarget,
    ProgramDraft,
)
from app.domain.workbench.program_inbox import OriginalPin, OriginalReceipt
from app.domain.workbench.registry_sources import RegisteredSource, SourceDraft


@dataclass(frozen=True)
class EnvironmentEvidence:
    owner_actor_id: UUID
    source_id: UUID
    request_id: UUID
    original_version: int
    image: dict[str, Any]
    base_revision: str
    requirements: dict[str, Any]
    requirements_digest: str
    state: str
    revision: int
    verified_revision: int | None
    selected_version: int | None
    fingerprint: str | None
    original_digest: str
    environment: dict[str, Any]


@dataclass(frozen=True)
class EnvironmentBinding:
    target_digest: str
    program_contract: dict[str, Any]
    verified: bool
    held: bool
    evidence: EnvironmentEvidence | None


class RegisteredDraft(Protocol):
    """A saved draft needs just the immutable source and version keys."""

    def __getitem__(self, name: str, /) -> object: ...


class ProgramStore(Protocol):
    async def environment_revision(
        self, fingerprint: str, *, lock: bool = False, exclusive: bool = False
    ) -> int: ...
    async def environment_impact(
        self, fingerprint: str, *, lock: bool
    ) -> dict[str, tuple[int, str | None]]: ...
    async def environment_bindings(
        self, fingerprint: str
    ) -> list[EnvironmentBinding]: ...

    async def accepted_environment(
        self,
        owner: str | UUID,
        source_id: UUID,
        version: int,
        *,
        selected: bool = False,
        lock: bool = False,
    ) -> EnvironmentEvidence | None: ...
    async def program_impact(
        self, owner: str, target: ProgramTarget
    ) -> dict[str, tuple[int, str | None]]: ...
    async def program_receipt(
        self, owner: str, operation: UUID, *, lock: bool = False
    ) -> dict[str, Any] | None: ...
    async def latest_program_receipt(
        self, owner: str, target: ProgramTarget, revision: int
    ) -> dict[str, Any]: ...
    async def acknowledge_program(
        self, owner: str, receipt: ProgramReceipt
    ) -> None: ...
    def deletion_meters(
        self, owner: str, target: ProgramTarget
    ) -> AsyncGenerator[dict[str, Any], None]: ...
    async def claim_program_deletions(self) -> list[dict[str, Any]]: ...
    async def erase_program(self, owner: str, deletion: ProgramReceipt) -> None: ...
    async def recommendation_receipt(
        self, owner: str, operation: UUID, *, lock: bool = False
    ) -> dict[str, Any] | None: ...
    async def recommendation_head(
        self, owner: str, target: ProgramTarget
    ) -> dict[str, Any]: ...
    async def append_recommendation(
        self, owner: str, command: Recommendation, generation: int
    ) -> dict[str, Any]: ...

    async def trial_originals(
        self, owner: str, task_id: str | UUID
    ) -> Sequence[OriginalReceipt]: ...
    async def assign_original(
        self, owner: str, task_id: str | UUID, pin: OriginalPin
    ) -> UUID | None: ...
    async def release_trial_originals(
        self, owner: str, task_id: str | UUID, verified: Sequence[UUID]
    ) -> None: ...
    async def lock_draft(
        self, owner: str, draft: UUID, operation: UUID | None = None
    ) -> None: ...
    async def draft_scope(self, owner: str, draft: UUID) -> UUID | None: ...
    async def program_draft(
        self, owner: str, draft: UUID, *, workdraft: UUID | None = None
    ) -> ProgramDraft | None: ...
    async def check_draft_origin(
        self, owner: str, origin: ProgramTarget, reviewed: DraftHead | None
    ) -> None: ...
    async def save_draft(
        self,
        owner: str,
        draft: UUID,
        edit: DraftEdit,
        stamp: str,
        *,
        workdraft: UUID | None = None,
    ) -> None: ...
    async def close_draft(
        self,
        owner: str,
        draft: UUID,
        decision: DraftDecision,
        saved: RegisteredDraft | None,
        *,
        workdraft: UUID | None = None,
        basis: str | None = None,
    ) -> None: ...
    async def adoption_matches(
        self, owner: str, draft: UUID, workdraft: UUID | None, basis: str
    ) -> bool: ...
    async def lock_direct_source(self, owner: str, source_id: UUID) -> None: ...
    async def register_direct_revision(
        self, owner: str, source_id: UUID, version: int, draft: SourceDraft
    ) -> RegisteredDraft: ...
    async def program_epoch(
        self,
        owner: str,
        source: ProgramTarget | RegisteredSource,
        *,
        task_id: str | UUID | None = None,
    ) -> int: ...
    async def program_trial(
        self,
        owner: str,
        pin: DraftTarget | ProgramTarget,
        *,
        trial_id: UUID | None = None,
        before: UUID | None = None,
    ) -> tuple[str | None, bool]: ...
