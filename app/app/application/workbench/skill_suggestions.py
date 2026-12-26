"""Only selected lines enter the model. A receipt never changes installed dependencies."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, overload
from uuid import UUID

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.bounded_turns import (
    approved_quote,
    enqueue,
    measured_turn,
    release_basis,
    release_offer,
)
from app.domain.workbench.ai_roles import EXECUTOR
from app.domain.workbench.bounded_turn import SKILL_SUGGESTIONS
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.skill_installation import SkillConfirmation
from app.domain.workbench.skill_suggestions import (
    CitedSuggestion,
    ProgramChoice,
    SuggestionApproval,
    SuggestionEvidence,
    SuggestionOffer,
    SuggestionReceipt,
    SuggestionRequest,
    SuggestionTurn,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities
    from app.application.workbench.instruction_requests import InstructionRequests


def _source(row: Mapping[str, Any]) -> str:
    # Expired previews can be collected and the same UUID submitted again.
    return digest(
        [str(row["preview_id"]), row["source_digest"], row["expires_at"].isoformat()]
    )


def _release(
    row: Mapping[str, Any] | None, request: SuggestionRequest
) -> tuple[str, dict[int, str]]:
    if not row or row["expired"] or not row["preview"]:
        raise StaleStateVersion("Review an active Skill preview")
    data = row["preview"]
    item = next((i for i in data["candidates"] if i["path"] == request.path), None)
    if (
        not item
        or item["digest"] != request.digest
        or item["nested"]
        or data["source"]["kind"] == "platform"
    ):
        raise StaleStateVersion("Review an editable Skill candidate")
    return _source(row), request.excerpt(item["instructions"])


async def _receipt(
    repo: WorkbenchStore,
    owner: str,
    preview_id: UUID,
    task: dict[str, Any],
    row: Mapping[str, Any] | None,
) -> SuggestionReceipt:
    snap = SuggestionTurn.load(task)
    if str(snap.owner) != owner or snap.preview_id != preview_id:
        raise NotFound("Skill request not found")
    record, refs = await measured_turn(repo, task, snap)
    current = bool(
        row and row["preview"] and not row["expired"] and _source(row) == snap.source
    )
    suggestions = []
    proof = None
    if current and record["state"] == "ready":
        _, material = _release(row, snap.request)
        result = refs["formal_result"]
        output = snap.validate_output(result["outputs"])
        if (
            digest(result["outputs"]) != result["outputs_digest"]
            or list(material) != snap.lines
        ):
            raise CapabilityError("Invalid Skill suggestion receipt")
        suggestions = [
            CitedSuggestion(**item.model_dump(), quote=material[item.line])
            for item in output.suggestions
        ]
        proof = digest([task["pack_digest"], result["outputs_digest"], material])
    return SuggestionReceipt.model_validate(
        dict(
            **record,
            preview_id=preview_id,
            target=snap.request.request(),
            current=current,
            suggestions=suggestions,
            proof=proof,
        )
    )


async def history(
    repo: WorkbenchStore,
    owner: str,
    preview_id: UUID | None,
    operation: UUID | None = None,
    before: UUID | None = None,
) -> SuggestionReceipt | None:
    if operation and before:
        raise CapabilityError("Choose a receipt or an earlier request")
    task = await repo.skill_suggestion(
        owner, preview_id, operation=operation, before=before
    )
    if not task:
        if operation:
            raise NotFound("Skill request not found")
        return None
    if preview_id is None:
        preview_id = SuggestionTurn.load(task).preview_id
    return await _receipt(
        repo, owner, preview_id, task, await repo.skill_import(owner, preview_id)
    )


@overload
async def review(
    svc: Capabilities, owner: str, preview_id: UUID, body: SuggestionApproval
) -> SuggestionReceipt: ...


@overload
async def review(
    svc: Capabilities, owner: str, preview_id: UUID, body: SuggestionRequest
) -> SuggestionReceipt | SuggestionOffer: ...


async def review(
    svc: Capabilities, owner: str, preview_id: UUID, body: SuggestionRequest
) -> SuggestionReceipt | SuggestionOffer:
    repo = svc.repo
    approved = isinstance(body, SuggestionApproval)
    async with repo.transaction(independent=True):
        row = await repo.skill_import(owner, preview_id, lock=approved)
        if isinstance(body, SuggestionApproval):
            prior = await repo.find_task_by_idempotency(
                tenant="default",
                owner_actor_id=owner,
                profile_id=SKILL_SUGGESTIONS,
                idempotency_key=str(body.operation_id),
            )
            if prior:
                snap = SuggestionTurn.load(prior)
                if snap.request != body or snap.preview_id != preview_id:
                    raise IdempotencyConflict("Check the original Skill request")
                return await _receipt(repo, owner, preview_id, prior, row)
        request = body.request() if isinstance(body, SuggestionApproval) else body
        source, material = _release(row, request)
        offer, route, sandbox = await release_offer(
            svc, owner, SKILL_SUGGESTIONS, source, request, material, SuggestionOffer
        )
        prior = await repo.skill_suggestion(owner, preview_id, basis=offer.basis)
        if prior:
            if approved:
                raise IdempotencyConflict("This excerpt already has a request")
            return await _receipt(repo, owner, preview_id, prior, row)
        if not isinstance(body, SuggestionApproval):
            return offer
        if body.basis != offer.basis:
            raise StaleStateVersion("Review this excerpt and model cost again")
        snapshot = SuggestionTurn(
            owner=UUID(owner),
            sandbox=sandbox["id"],
            quote=route,
            preview_id=preview_id,
            request=body,
            source=source,
            lines=list(material),
        )
        task_id = await enqueue(repo, snapshot, {"operation": str(body.operation_id)})
        task = await repo.get_task(task_id)
        return await _receipt(repo, owner, preview_id, task, row)


async def approved_job(
    engine: InstructionRequests, owner: str, task: dict[str, Any], caller: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    snap = SuggestionTurn.load(task)
    repo = engine.repo
    row = await repo.skill_import(owner, snap.preview_id, lock=True)
    try:
        source, material = _release(row, snap.request)
    except StaleStateVersion:
        raise CapabilityError("The Skill preview is no longer active") from None
    sandbox = await repo.current_sandbox(owner, for_update=True)
    if (
        not sandbox
        or source != snap.source
        or snap.request.basis
        != release_basis(
            SKILL_SUGGESTIONS,
            owner,
            snap.source,
            snap.request.request(),
            material,
            snap.quote,
            sandbox,
        )
    ):
        raise CapabilityError("The approved Skill excerpt changed")
    route = await approved_quote(engine, owner, task, caller, snap, EXECUTOR)
    return route, snap.job(material)


async def attach_evidence(
    repo: WorkbenchStore,
    owner: str,
    preview_id: UUID,
    body: SkillConfirmation,
    fields: dict[str, Any],
) -> None:
    """Resolve adoption under the install lock, with no model call or account binding."""
    receipts = {}
    for choice in body.adoptions:
        op = choice.operation_id
        if op not in receipts:
            receipts[op] = await history(repo, owner, preview_id, op)
        saved = receipts[op]
        requirement = (
            fields["program_requirements"][choice.program]
            if isinstance(choice, ProgramChoice)
            else fields["tool_requirements"][choice.requirement]
        )
        if (
            saved is None
            or saved.proof != choice.proof
            or saved.target.path != body.path
            or saved.target.digest != body.digest
            or choice.index >= len(saved.suggestions)
            or requirement["origin"] != "confirmed"
        ):
            raise StaleStateVersion("Review the current proposal and target")
        item = saved.suggestions[choice.index]
        if requirement["purpose"] != item.purpose:
            raise StaleStateVersion("Keep the manual purpose separate")
        evidence = SuggestionEvidence(
            operation_id=op,
            proof=choice.proof,
            index=choice.index,
            resource=item.resource,
            line=item.line,
            quote=item.quote,
        )
        requirement["suggestion"] = evidence.model_dump(mode="json")
