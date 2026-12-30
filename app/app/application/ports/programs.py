from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from app.domain.workbench.program_controls import (
    ProgramChange,
    ProgramImpact,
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
from app.domain.workbench.registry_sources import (
    ProgramEnvironment,
    ProgramEnvironmentRequestCommand,
    RegisteredSource,
    SelectEnvironment,
    SourceDraft,
)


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


type Record = dict[str, Any]


class ProgramStore(Protocol):
    async def lock_program_environment_request(
        self, owner: str, target: ProgramTarget
    ) -> None: ...
    async def change_program(
        self,
        owner: str,
        command: ProgramChange,
        proof: str,
        impact: ProgramImpact,
        fingerprint: str | None,
    ) -> None: ...
    async def original_receipt(
        self, owner: str, action: UUID, *, lock: bool = False
    ) -> OriginalReceipt | None: ...
    async def claim_original(self, owner: str, offer: OriginalReceipt) -> bool: ...
    async def update_original(
        self,
        owner: str,
        receipt: OriginalReceipt,
        status: str,
        *,
        sealed: bytes | None = None,
    ) -> OriginalReceipt | None: ...
    async def available_originals(
        self, owner: str, after: UUID | None, limit: int
    ) -> list[OriginalReceipt]: ...
    async def sealed_input(
        self, owner: str, task_id: str | UUID, pin: OriginalPin
    ) -> bytes | None: ...
    async def originals_to_check(self) -> Sequence[tuple[UUID, UUID]]: ...
    async def direct_revision(
        self,
        owner: str,
        source_id: str | UUID,
        version: int,
        digest: str,
        *,
        management: bool = False,
    ) -> Mapping[str, Any]: ...
    async def platform_editions(
        self, pins: Sequence[Mapping[str, str | int]], *, lock: bool = False
    ) -> Sequence[Mapping[str, Any]]: ...
    async def program_checks(
        self,
        owner: str,
        subject: str,
        request_id: UUID,
        method_id: UUID,
        workdraft_id: UUID,
        after: UUID | None,
    ) -> Sequence[Mapping[str, Any]]: ...
    async def platform_revision(
        self, source: RegisteredSource, release: str
    ) -> Mapping[str, Any]: ...
    async def program_environment(
        self,
        owner: str,
        source_id: UUID,
        version: int,
        source_digest: str,
        *,
        for_submission: bool = False,
    ) -> tuple[ProgramEnvironment, Record | None, bool]: ...
    async def submit_program_environment_request(
        self,
        owner: str,
        command: ProgramEnvironmentRequestCommand,
        required: ProgramEnvironment,
    ) -> Mapping[str, Any]: ...
    async def lock_program_task(self, owner: str, call: Record) -> None: ...
    async def reject_unstarted_program(self, owner: str, task: Record) -> None: ...
    async def bind_program_attempt(
        self, owner: str, task: Record, attempt_id: str, call_id: str
    ) -> None: ...
    async def compare_program_versions(
        self, owner: str, source_id: UUID, version: int
    ) -> Mapping[str, Any]: ...
    async def selection_receipt(
        self, owner: str, operation: UUID, proof: str
    ) -> Mapping[str, Any] | None: ...
    async def lock_selection(self, owner: str, operation: UUID) -> None: ...
    async def save_selection(
        self, owner: str, cmd: SelectEnvironment, proof: str, access: str
    ) -> Mapping[str, Any]: ...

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
