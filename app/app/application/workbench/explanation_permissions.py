"""A reopen can consume a reviewed permission once. A lookup never consumes it."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from app.application.ports.program_assistance import SavedExplanation
from app.application.ports.workbench import WorkbenchStore
from app.application.workbench import program_assistance as assistance
from app.application.workbench import program_drafts
from app.domain.workbench.bounded_turn import PROGRAM_ASSISTANCE
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.explanation_permissions import (
    Allow,
    Check,
    Complete,
    ExplanationApproval,
    ExplanationPermission,
    PermissionCommand,
    Withdraw,
)
from app.domain.workbench.program_drafts import ProgramDraft

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def _view(
    repo: WorkbenchStore, owner: str, row: ProgramDraft, saved: SavedExplanation | None
) -> ExplanationPermission:
    if not saved or saved.draft_id != row.draft_id:
        raise NotFound("Explanation permission not found")
    receipt = None
    if saved.task_id:
        task = await repo.program_request(
            owner, row.draft_id, operation=saved.operation_id
        )
        if not task or task["id"] != saved.task_id:
            raise IdempotencyConflict("Check the original explanation request")
        receipt = await assistance.receipt_for(repo, owner, row, task)
    if saved.withdrawn_at:
        status = "withdrawn"
    elif receipt:
        status = "used"
    elif not assistance.matches(row, saved):
        status = "changed"
    elif saved.expired:
        status = "expired"
    else:
        status = "allowed"
    return ExplanationPermission.model_validate(
        {
            k: getattr(saved, k)
            for k in (
                "draft_id",
                "operation_id",
                "stamp",
                "revision",
                "offer",
                "first_line",
                "last_line",
                "expires_at",
            )
        }
        | dict(status=status, receipt=receipt)
    )


async def _grant(
    svc: Capabilities, owner: str, row: ProgramDraft, approval: ExplanationApproval
) -> None:
    repo = svc.repo
    draft = row.draft_id
    other = await repo.explanation_permission(owner, draft=draft, revision=row.revision)
    if other and not (other.expired or other.withdrawn_at):
        raise IdempotencyConflict("Check the existing permission")
    if await repo.find_task_by_idempotency(
        tenant="default",
        owner_actor_id=owner,
        profile_id=PROGRAM_ASSISTANCE,
        idempotency_key=str(approval.operation_id),
    ) or await repo.explanation_started(owner, draft, row.revision):
        raise IdempotencyConflict("Check the existing explanation request")
    offer, _, _ = await assistance.price(svc, owner, row, approval.request())
    if approval.basis != offer.basis:
        raise StaleStateVersion("Review the exact release and price again")
    await repo.permit_explanation(owner, draft, approval, offer)


async def manage(
    svc: Capabilities,
    owner: str,
    draft: UUID,
    command: PermissionCommand,
    *,
    workdraft: UUID | None = None,
) -> ExplanationPermission | None:
    repo = svc.repo
    op = (
        command.approval.operation_id
        if isinstance(command, Allow)
        else command.operation_id
    )
    async with repo.transaction(independent=True):
        if op:
            await repo.lock_program_operation(owner, op)
        await repo.lock_draft(owner, draft)
        row = await program_drafts.read(repo, owner, draft, workdraft=workdraft)
        if not op:
            saved = await repo.explanation_permission(
                owner, draft=draft, revision=row.revision
            )
            return await _view(repo, owner, row, saved) if saved else None
        saved = await repo.explanation_permission(owner, operation=op)
        if isinstance(command, Allow) and not saved:
            await _grant(svc, owner, row, command.approval)
        else:
            current = await _view(repo, owner, row, saved)
            if isinstance(command, Allow):
                if current.approval().model_dump() != command.approval.model_dump():
                    raise IdempotencyConflict("Check the original permission")
                return current
            if isinstance(command, Check):
                return current
            if isinstance(command, Withdraw):
                receipt = current.receipt
                if current.status == "withdrawn" or (
                    receipt
                    and (
                        receipt.meter != "not_called"
                        or receipt.state not in ("queued", "processing")
                    )
                ):
                    return current
                await repo.withdraw_explanation(owner, draft, op)
            elif isinstance(command, Complete):
                if (
                    command.revision != current.revision
                    or command.stamp != current.stamp
                ):
                    raise StaleStateVersion("Check the authorized revision")
                if current.status != "allowed":
                    return current
                approval = current.approval()
                terms = await assistance.price(svc, owner, row, approval.request())
                task = await assistance.start(repo, owner, draft, approval, *terms)
                await repo.use_explanation(owner, draft, op, task)
        return await _view(
            repo, owner, row, await repo.explanation_permission(owner, operation=op)
        )
