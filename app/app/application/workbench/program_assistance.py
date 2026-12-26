"""The draft owns its content. A metered suggestion cannot edit or register it."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import ValidationError

from app.application.ports.program_assistance import ProposalDecision, SavedExplanation
from app.application.ports.workbench import WorkbenchStore
from app.application.workbench import program_drafts
from app.application.workbench.bounded_turns import (
    approved_quote,
    enqueue,
    measured_turn,
    release_basis,
    release_offer,
)
from app.domain.workbench.ai_roles import EXECUTOR
from app.domain.workbench.bounded_turn import PROGRAM_ASSISTANCE
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import IdempotencyConflict, StaleStateVersion
from app.domain.workbench.program_assistance import (
    AssistanceApproval,
    AssistanceChoice,
    AssistanceQuote,
    AssistanceReceipt,
    AssistanceRequest,
    Code,
    Explanation,
    ProgramTurn,
)
from app.domain.workbench.program_drafts import (
    DraftEdit,
    IncompleteProgram,
    ProgramDraft,
    ProgramFields,
)
from app.domain.workbench.program_inspection import InspectionRequest, inspect_candidate

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities
    from app.application.workbench.instruction_requests import InstructionRequests


def matches(row: ProgramDraft, request: AssistanceRequest | SavedExplanation) -> bool:
    return (
        row.fields is not None
        and row.revision == request.revision
        and row.stamp == request.stamp
        and row.reviewed == row.latest
    )


async def _released(
    repo: WorkbenchStore, owner: str, row: ProgramDraft, request: AssistanceRequest
) -> dict[str, str]:
    if row.fields is None or not matches(row, request):
        raise StaleStateVersion("Review the current draft before sending")
    if row.origin:
        await repo.check_draft_origin(owner, row.origin, row.reviewed)
    material = request.material(row.fields)
    if request.action == "explain":
        report = await asyncio.to_thread(
            inspect_candidate,
            InspectionRequest(
                candidate_id=row.draft_id,
                revision=row.revision,
                filename=row.fields.filename,
                content=row.fields.content,
            ),
        )
        if report.status != "parsed" or report.purpose:
            raise CapabilityError("Check the existing static review first")
    return material


async def receipt_for(
    repo: WorkbenchStore,
    owner: str,
    row: ProgramDraft,
    task: dict[str, Any],
    decision: ProposalDecision | None = None,
) -> AssistanceReceipt:
    snap = ProgramTurn.load(task)
    if snap.draft_id != row.draft_id or str(snap.owner) != owner:
        raise CapabilityError("Invalid program request scope")
    record, refs = await measured_turn(repo, task, snap)
    proposal = None
    proof = None
    if record["state"] == "ready":
        decision = decision or await repo.program_decision(
            owner, row.draft_id, task["id"]
        )
        if decision:
            record["state"] = "adopted" if decision.applied_revision else "dismissed"
        elif row.fields:
            result = refs["formal_result"]
            proposal = snap.validate_output(result["outputs"])
            if digest(result["outputs"]) != result["outputs_digest"]:
                raise CapabilityError("Invalid proposal receipt")
            proof = digest([task["pack_digest"], result["outputs_digest"]])
    return AssistanceReceipt.model_validate(
        dict(
            **record,
            action=snap.request.action,
            draft_id=snap.draft_id,
            first_line=snap.request.first_line,
            last_line=snap.request.last_line,
            current=matches(row, snap.request),
            proposal=proposal,
            proposal_digest=proof,
            decision_id=decision.decision_id if decision else None,
            applied_revision=decision.applied_revision if decision else None,
        )
    )


async def history(
    repo: WorkbenchStore,
    owner: str,
    draft: UUID,
    operation: UUID | None = None,
    before: UUID | None = None,
    *,
    workdraft: UUID | None = None,
) -> AssistanceReceipt | None:
    row = await program_drafts.read(repo, owner, draft, workdraft=workdraft)
    task = await repo.program_request(owner, draft, operation=operation, before=before)
    return await receipt_for(repo, owner, row, task) if task else None


async def price(
    svc: Capabilities, owner: str, row: ProgramDraft, request: AssistanceRequest
) -> tuple[AssistanceQuote, dict[str, Any], dict[str, Any]]:
    draft = row.draft_id
    repo = svc.repo
    material = await _released(repo, owner, row, request)
    return await release_offer(
        svc, owner, PROGRAM_ASSISTANCE, draft, request, material, AssistanceQuote
    )


async def start(
    repo: WorkbenchStore,
    owner: str,
    draft: UUID,
    body: AssistanceApproval,
    offer: AssistanceQuote,
    route: dict[str, Any],
    sandbox: dict[str, Any],
) -> str:
    if body.basis != offer.basis:
        raise StaleStateVersion("Review the exact release and price again")
    snapshot = ProgramTurn(
        owner=UUID(owner),
        sandbox=sandbox["id"],
        quote=route,
        draft_id=draft,
        request=body,
    )
    return await enqueue(
        repo,
        snapshot,
        {"operation": str(body.operation_id), "action": body.action},
    )


async def review(
    svc: Capabilities,
    owner: str,
    draft: UUID,
    body: AssistanceRequest,
    *,
    workdraft: UUID | None = None,
) -> AssistanceQuote | AssistanceReceipt:
    repo = svc.repo
    request = body.request() if isinstance(body, AssistanceApproval) else body
    async with repo.transaction(independent=True):
        if isinstance(body, AssistanceApproval):
            await repo.lock_program_operation(owner, body.operation_id)
        await repo.lock_draft(owner, draft)
        row = await program_drafts.read(repo, owner, draft, workdraft=workdraft)
        if isinstance(body, AssistanceApproval):
            prior = await repo.find_task_by_idempotency(
                tenant="default",
                owner_actor_id=owner,
                profile_id=PROGRAM_ASSISTANCE,
                idempotency_key=str(body.operation_id),
            )
            if prior:
                snap = ProgramTurn.load(prior)
                if snap.draft_id != draft or snap.request != body:
                    raise IdempotencyConflict("Check the original request")
                return await receipt_for(repo, owner, row, prior)
        offer, route, sandbox = await price(svc, owner, row, request)
        prior = await repo.program_request(owner, draft, basis=offer.basis)
        if prior:
            if isinstance(body, AssistanceApproval):
                raise IdempotencyConflict("This request already has an operation")
            return await receipt_for(repo, owner, row, prior)
        if not isinstance(body, AssistanceApproval):
            return offer
        if await repo.explanation_permission(owner, operation=body.operation_id):
            raise IdempotencyConflict("Check the original permission")
        if body.action == "explain":
            saved = await repo.explanation_permission(
                owner, draft=draft, revision=row.revision
            )
            if saved and not (saved.withdrawn_at or saved.expired or saved.task_id):
                raise IdempotencyConflict("Withdraw the existing permission first")
        await start(repo, owner, draft, body, offer, route, sandbox)
        task = await repo.program_request(owner, draft, operation=body.operation_id)
        if task is None:
            raise StaleStateVersion("Check the original program request")
        return await receipt_for(repo, owner, row, task)


async def approved_job(
    engine: InstructionRequests, owner: str, task: dict[str, Any], caller: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    snap = ProgramTurn.load(task)
    repo = engine.repo
    await repo.lock_draft(owner, snap.draft_id)
    if snap.request.action == "explain":
        permission = await repo.explanation_permission(owner, operation=snap.request_id)
        if permission and (
            permission.withdrawn_at
            or permission.expired
            or permission.task_id != task["id"]
            or permission.draft_id != snap.draft_id
            or permission.offer["basis"] != snap.request.basis
        ):
            raise CapabilityError(
                "The explanation permission no longer covers this request"
            )
    scope = await repo.draft_scope(owner, snap.draft_id)
    row = await program_drafts.read(repo, owner, snap.draft_id, workdraft=scope)
    try:
        material = await _released(repo, owner, row, snap.request)
    except StaleStateVersion:
        raise CapabilityError("The approved draft has changed") from None
    sandbox = await repo.current_sandbox(owner, for_update=True)
    if not sandbox or snap.request.basis != release_basis(
        PROGRAM_ASSISTANCE,
        owner,
        snap.draft_id,
        snap.request.request(),
        material,
        snap.quote,
        sandbox,
    ):
        raise CapabilityError("The approved release changed")
    route = await approved_quote(engine, owner, task, caller, snap, EXECUTOR)
    return route, snap.job(material)


def _adopt(
    fields: ProgramFields, request: AssistanceRequest, proposal: Code | Explanation
) -> ProgramFields:
    values = fields.model_dump()
    if isinstance(proposal, Explanation):
        if fields.purpose.strip() or "purpose" in fields.manual:
            raise StaleStateVersion("Keep the author's description")
        values.update(purpose=proposal.purpose, manual=[*fields.manual, "purpose"])
    elif isinstance(proposal, Code):
        values.update(content=request.replace(fields, proposal.code))
    else:
        raise CapabilityError("No confirmed proposal")
    try:
        return ProgramFields.model_validate(values)
    except ValidationError:
        raise IncompleteProgram("Check proposed draft size") from None


async def choose(
    repo: WorkbenchStore,
    owner: str,
    draft: UUID,
    operation: UUID,
    body: AssistanceChoice,
    *,
    workdraft: UUID | None = None,
) -> AssistanceReceipt:
    async with repo.transaction(independent=True):
        await repo.lock_draft(owner, draft)
        row = await program_drafts.read(repo, owner, draft, workdraft=workdraft)
        task = await repo.program_request(owner, draft, operation=operation)
        if task is None:
            raise StaleStateVersion("Check the original program request")
        decision = await repo.program_decision(owner, draft, task["id"])
        proof = digest(body.model_dump(mode="json"))
        if decision:
            if decision.request_digest != proof:
                raise IdempotencyConflict("A proposal decision was already recorded")
            return await receipt_for(repo, owner, row, task, decision)
        receipt = await receipt_for(repo, owner, row, task)
        if not receipt.proposal or receipt.proposal_digest != body.proposal_digest:
            raise StaleStateVersion("Check original proposal")
        if row.stamp != body.stamp or row.revision != body.revision:
            raise StaleStateVersion("Compare the current draft")
        revision = None
        if body.action == "adopt":
            snap = ProgramTurn.load(task)
            if not row.fields or not receipt.current:
                raise StaleStateVersion("This suggestion belongs to an earlier draft")
            if row.origin:
                await repo.check_draft_origin(owner, row.origin, row.reviewed)
            edit = DraftEdit(
                revision=row.revision,
                origin=row.origin,
                compared=row.compared,
                fields=_adopt(row.fields, snap.request, receipt.proposal),
            )
            row = await program_drafts.write(
                repo, owner, draft, edit, workdraft=workdraft
            )
            revision = row.revision
        await repo.record_program_choice(
            owner, draft, task["id"], body.decision_id, proof, revision
        )
        if task is None:
            raise StaleStateVersion("Check the original program request")
        return await receipt_for(repo, owner, row, task)
