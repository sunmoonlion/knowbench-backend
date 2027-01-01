"""Resolve the tool scope, then use the same editor operations as the center."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from uuid import UUID

from app.application.classification_replica import Replica
from app.application.ports.workbench import WorkbenchStore
from app.application.workbench import (
    explanation_permissions,
    program_assistance,
    program_drafts,
    program_trials,
    source_tasks,
)
from app.domain.workbench import workshop_editor as commands
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound
from app.domain.workbench.program_drafts import DraftDecision, ProgramDraft
from app.domain.workbench.program_inspection import inspect_candidate
from app.domain.workbench.script_pricing import ScriptOperation

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def _adoption_status(
    repo: WorkbenchStore,
    owner: str,
    workdraft: UUID,
    draft: UUID,
    cmd: commands.CheckAdoption,
) -> ProgramDraft | None:
    row = await program_drafts.read(repo, owner, draft, workdraft=workdraft)
    if not row.operation_id:
        return None
    if (
        row.operation_id != cmd.operation_id
        or row.revision != cmd.revision
        or row.stamp != cmd.stamp
        or not row.saved
        or row.saved.digest != cmd.review.digest
        or not await repo.adoption_matches(
            owner, draft, workdraft, digest(cmd.review.model_dump(mode="json"))
        )
    ):
        raise IdempotencyConflict("Review the original adoption")
    return row


async def edit(
    svc: Capabilities,
    owner: str,
    workdraft: UUID,
    draft: UUID,
    cmd: commands.EditorCommand,
    replica: Replica | None = None,
) -> commands.EditorResult:
    repo = svc.repo
    if isinstance(cmd, commands.Open):
        return await repo.program_draft(owner, draft, workdraft=workdraft)
    if isinstance(cmd, commands.Inspect):
        # candidate_id correlates unsaved text, it does not select stored bytes.
        return await asyncio.to_thread(inspect_candidate, cmd.body)
    if isinstance(cmd, commands.Save):
        return await program_drafts.write(
            repo, owner, draft, cmd.body, workdraft=workdraft
        )
    if isinstance(cmd, commands.Candidate):
        async with repo.transaction():
            source, _, _ = await program_drafts.candidate(
                repo, owner, draft, cmd.revision, cmd.stamp, workdraft=workdraft
            )
        return commands.WorkshopCandidate(
            program_access=ScriptOperation.author_access(
                svc.operations.script_tariff, source.program_contract
            ),
            source=source,
            baseline=source.program_contract.environment.is_baseline(),
        )
    if isinstance(cmd, commands.CheckAdoption):
        return await _adoption_status(repo, owner, workdraft, draft, cmd)
    if isinstance(cmd, (commands.Discard, commands.Adopt)):
        adoption = cmd.review if isinstance(cmd, commands.Adopt) else None
        decision = DraftDecision(
            revision=cmd.revision,
            stamp=cmd.stamp,
            operation_id=cmd.operation_id,
            action="register" if adoption else "discard",
        )
        return await program_drafts.decide(
            svc,
            owner,
            draft,
            decision,
            workdraft=workdraft,
            adoption=adoption,
            replica=replica,
        )
    if isinstance(
        cmd, (commands.TrialRun, commands.TrialReview, commands.Trials, commands.Stop)
    ):
        if cmd.body.draft_id != draft:
            raise NotFound("Review the current tool")
        if isinstance(cmd, commands.TrialReview):
            return await source_tasks.preview(svc, owner, cmd.body, workdraft=workdraft)
        if isinstance(cmd, commands.TrialRun):
            await source_tasks.submit(svc, owner, cmd.body, workdraft=workdraft)
            return await program_trials.history(
                repo,
                owner,
                cmd.body.pin(),
                trial_id=cmd.body.trial_id,
                workdraft=workdraft,
            )
        if isinstance(cmd, commands.Stop):
            return await program_trials.stop(
                svc, owner, cmd.body, cmd.trial_id, cmd.stop, workdraft=workdraft
            )
        return await program_trials.history(
            repo,
            owner,
            cmd.body,
            trial_id=cmd.operation,
            before=cmd.before,
            workdraft=workdraft,
        )
    if isinstance(cmd, commands.Permission):
        return await explanation_permissions.manage(
            svc, owner, draft, cmd.body, workdraft=workdraft
        )
    if isinstance(cmd, (commands.SuggestionReview, commands.Suggest)):
        return await program_assistance.review(
            svc, owner, draft, cmd.body, workdraft=workdraft
        )
    if isinstance(cmd, commands.Suggestions):
        return await program_assistance.history(
            repo, owner, draft, cmd.operation, cmd.before, workdraft=workdraft
        )
    return await program_assistance.choose(
        repo, owner, draft, cmd.operation, cmd.body, workdraft=workdraft
    )
