"""Edits stay in the author's workspace. Registration and its receipt commit together."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.program_drafts import (
    DraftDecision,
    DraftEdit,
    DraftSource,
    IncompleteProgram,
    ProgramDraft,
    WorkshopAdoption,
)
from app.domain.workbench.program_inspection import InspectionRequest, inspect_candidate
from app.domain.workbench.registry_sources import SourceDraft


def _stamp(owner: str, draft: UUID, edit: DraftEdit) -> str:
    return digest([str(owner), str(draft), edit.model_dump(mode="json")])


async def read(
    repo: WorkbenchStore, owner: str, draft: UUID, *, workdraft: UUID | None = None
) -> ProgramDraft:
    row = await repo.program_draft(owner, draft, workdraft=workdraft)
    if not row:
        raise NotFound("Program draft not found")
    return row


async def write(
    repo: WorkbenchStore,
    owner: str,
    draft: UUID,
    edit: DraftEdit,
    *,
    workdraft: UUID | None = None,
) -> ProgramDraft:
    if workdraft and edit.origin:
        raise StaleStateVersion("Use the center to revise an existing program")
    async with repo.transaction():
        await repo.lock_draft(owner, draft)
        current = await repo.program_draft(owner, draft, workdraft=workdraft)
        stamp = _stamp(owner, draft, edit)
        if current:
            if current.operation_id:
                raise StaleStateVersion("This draft is closed")
            if current.revision == edit.revision + 1 and current.stamp == stamp:
                return current
        if (current.revision if current else 0) != edit.revision:
            raise StaleStateVersion("Review the other draft revision")
        if current and current.origin != edit.origin:
            raise StaleStateVersion("The starting program revision cannot change")
        if edit.origin and (not current or edit.compared != current.compared):
            await repo.lock_direct_source(owner, edit.origin.source_id)
            if current and not edit.compared:
                raise StaleStateVersion("Review the latest version")
            await repo.check_draft_origin(owner, edit.origin, edit.compared)
        await repo.save_draft(owner, draft, edit, stamp, workdraft=workdraft)
        return await read(repo, owner, draft, workdraft=workdraft)


async def checked_program(owner: str, row: ProgramDraft) -> SourceDraft:
    draft = row.draft_id
    if row.operation_id or not row.fields:
        raise StaleStateVersion("This draft is closed")
    edit = DraftEdit(
        revision=row.revision - 1,
        origin=row.origin,
        compared=row.compared,
        fields=row.fields,
    )
    if _stamp(owner, draft, edit) != row.stamp:
        raise StaleStateVersion("Draft no longer matches the checked content")
    program = row.fields.program()
    # Inspect the locked bytes, never a report supplied by the editor.
    report = await asyncio.to_thread(
        inspect_candidate,
        InspectionRequest(
            candidate_id=draft,
            revision=row.revision,
            content=row.fields.content,
            filename=row.fields.filename,
        ),
    )
    if report.status != "parsed":
        raise IncompleteProgram("Check the Python source before running or registering")
    return program


async def candidate(
    repo: WorkbenchStore,
    owner: str,
    draft: UUID,
    revision: int,
    stamp: str,
    *,
    workdraft: UUID | None = None,
) -> tuple[DraftSource, SourceDraft, int]:
    """Rebuild the exact saved candidate. There is no provisional registration."""
    await repo.lock_draft(owner, draft)
    row = await read(repo, owner, draft, workdraft=workdraft)
    if row.revision != revision or row.stamp != stamp:
        raise StaleStateVersion("Review the current program draft")
    program = await checked_program(owner, row)
    epoch = 0
    if row.origin:
        await repo.check_draft_origin(owner, row.origin, row.reviewed)
        epoch = await repo.program_epoch(owner, row.origin)
    source = DraftSource(
        draft_id=draft,
        revision=revision,
        stamp=stamp,
        digest=program.content_digest(),
        name=program.name,
        kind=program.kind,
        program_contract=program.program_contract,
        origin=row.origin,
    )
    return source, program, epoch


async def _check_trial(
    repo: WorkbenchStore,
    owner: str,
    row: ProgramDraft,
    program: SourceDraft,
    adoption: WorkshopAdoption,
    workdraft: UUID | None,
) -> None:
    from app.application.workbench.program_trials import history
    from app.domain.workbench.program_drafts import DraftTarget

    if adoption.digest != program.content_digest():
        raise StaleStateVersion("Check the reviewed program content")
    pin = DraftTarget(
        draft_id=row.draft_id,
        revision=row.revision,
        stamp=row.stamp,
        digest=adoption.digest,
    )
    receipt = await history(
        repo, owner, pin, trial_id=adoption.trial_id, workdraft=workdraft
    )
    if (
        not receipt
        or receipt.state != "succeeded"
        or receipt.comparison != "matched"
        or adoption.entry not in program.program_contract.entries()
        or receipt.entry_key
        != (adoption.entry if program.program_contract.alternatives else None)
        or not receipt.received_inputs
    ):
        raise StaleStateVersion(
            "Check the trial against an independent expected result"
        )


async def decide(
    repo: WorkbenchStore,
    owner: str,
    draft: UUID,
    command: DraftDecision,
    *,
    workdraft: UUID | None = None,
    adoption: WorkshopAdoption | None = None,
) -> ProgramDraft:
    if bool(adoption) != (workdraft is not None and command.action == "register"):
        raise StaleStateVersion("Confirm adoption from the current tool")
    basis = digest(adoption.model_dump(mode="json")) if adoption else None
    async with repo.transaction():
        await repo.lock_draft(owner, draft, command.operation_id)
        row = await read(repo, owner, draft, workdraft=workdraft)
        matches = row.revision == command.revision and row.stamp == command.stamp
        if row.operation_id == command.operation_id:
            if not matches or (row.saved is not None) != (command.action == "register"):
                raise IdempotencyConflict("Operation already used for another decision")
            if basis and not await repo.adoption_matches(
                owner, draft, workdraft, basis
            ):
                raise IdempotencyConflict("Adoption differs from the original request")
            return row
        if not matches or not row.fields:
            raise StaleStateVersion("The program draft changed")
        saved = None
        if command.action == "register":
            program = await checked_program(owner, row)
            if adoption:
                await _check_trial(repo, owner, row, program, adoption, workdraft)
            if row.origin:
                await repo.lock_direct_source(owner, row.origin.source_id)
                await repo.check_draft_origin(owner, row.origin, row.reviewed)
            saved = await repo.register_direct_revision(
                owner,
                row.origin.source_id if row.origin else uuid4(),
                row.reviewed.version + 1 if row.reviewed else 1,
                program,
            )
        await repo.close_draft(
            owner, draft, command, saved, workdraft=workdraft, basis=basis
        )
        return await read(repo, owner, draft, workdraft=workdraft)
