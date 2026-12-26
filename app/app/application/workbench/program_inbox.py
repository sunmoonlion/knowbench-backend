"""Owner-confirmed downloads from original workbench lookups. Never retry a claim."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.agent_service import AgentRefused, OriginalCollector
from app.application.workbench.link_dispatch import route
from app.application.workbench.original_sources import PairedSource, original_source
from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityOutcomeUnknown,
)
from app.domain.workbench.errors import (
    IdempotencyConflict,
    NotFound,
    StaleStateVersion,
    WorkbenchError,
)
from app.domain.workbench.formal_execution import FormalTaskSnapshot
from app.domain.workbench.formal_method_execution_generated import (
    FormalMethodExecutionRequest,
    ProgramOriginalRef,
)
from app.domain.workbench.link_operations import PickOriginal
from app.domain.workbench.program_execution import ProgramJob
from app.domain.workbench.program_inbox import (
    RETENTION_MINUTES,
    AvailableOriginals,
    OriginalDecision,
    OriginalPin,
    OriginalReceipt,
    OriginalRef,
    TrialOriginal,
    open_input,
    seal_input,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def _visible(
    repo: WorkbenchStore, owner: str, sid: UUID, action: UUID
) -> dict[str, Any]:
    await repo.get_session(str(sid), owner_actor_id=owner, visible_only=True)
    call = await repo.capability_call(owner, str(action))
    if call["session_id"] != str(sid):
        raise NotFound("Original not found in this session")
    return call


async def _invalid(
    svc: Capabilities, owner: str, receipt: OriginalReceipt
) -> Literal["expired", "revoked", "unknown"] | None:
    if receipt.status not in ("requesting", "staged"):
        return None
    if receipt.approved_at is None or receipt.expires_at is None:
        return "unknown"
    now = datetime.now(UTC)
    if (
        receipt.status == "requesting"
        and receipt.approved_at + timedelta(minutes=1) <= now
    ):
        return "unknown"
    if receipt.expires_at <= now:
        return "expired"
    try:
        call = await _visible(
            svc.repo, owner, receipt.target.session_id, receipt.target.call_id
        )
        current, _ = await original_source(svc, owner, call)
        if current.basis == receipt.basis and current.target == receipt.target:
            return None
    except WorkbenchError:
        pass
    return "revoked"


async def _has_directory(
    repo: WorkbenchStore, owner: str, paired: dict[str, Any], *, lock: bool = False
) -> bool:
    """A necessary condition only. Link enforces the live path policy locally."""
    environment = await repo.get_environment(
        paired["environment_id"], owner_actor_id=owner, for_update=lock
    )
    return bool(environment.get("roots"))


async def inspect(
    svc: Capabilities, owner: str, sid: UUID, action: UUID
) -> OriginalReceipt:
    async with svc.repo.transaction():
        call = await _visible(svc.repo, owner, sid, action)
        receipt = await svc.repo.original_receipt(owner, action)
        if not receipt:
            offer, source = await original_source(svc, owner, call)
            if isinstance(source, PairedSource) and not await _has_directory(
                svc.repo, owner, call["detail"]["operation"]["paired"]
            ):
                return offer.model_copy(update={"status": "needs_directory"})
            return offer
        if status := await _invalid(svc, owner, receipt):
            # GET does not write. Cleanup is confirmed only by cleared_at.
            return receipt.model_copy(update={"status": status})
        return receipt


async def _finish(
    svc: Capabilities,
    owner: str,
    claim: OriginalReceipt,
    status: Literal["failed", "staged", "unknown"],
    *,
    sealed: bytes | None = None,
) -> OriginalReceipt:
    repo = svc.repo
    async with repo.transaction(independent=True):
        current = await repo.original_receipt(owner, claim.target.call_id, lock=True)
        if not current:
            raise CapabilityOutcomeUnknown("Check the original file receipt")
        if current.status != "requesting":
            return current
        reason = await _invalid(svc, owner, current)
        saved = await repo.update_original(
            owner, current, reason or status, sealed=None if reason else sealed
        )
        if not saved:
            # Expiry at the UPDATE boundary also prevents retaining a late file.
            saved = await repo.update_original(owner, current, "expired")
        if not saved:
            raise CapabilityOutcomeUnknown("Check the original file receipt")
        return saved


async def decide(
    svc: Capabilities, owner: str, sid: UUID, action: UUID, decision: OriginalDecision
) -> OriginalReceipt:
    repo = svc.repo
    async with repo.transaction(independent=True):
        call = await _visible(repo, owner, sid, action)
        previous = await repo.original_receipt(owner, action, lock=True)
        if previous:
            if previous.basis != decision.basis:
                raise IdempotencyConflict("Use the original file receipt")
            if previous.status in ("requesting", "staged"):
                status = await _invalid(svc, owner, previous)
                if decision.action == "discard":
                    status = status or "discarded"
                if status:
                    saved = await repo.update_original(owner, previous, status)
                    if not saved:
                        raise StaleStateVersion("Check the original file receipt")
                    return saved
            return previous
        if decision.action != "download":
            raise NotFound("File receipt not found")
        offer, source = await original_source(svc, owner, call)
        if decision.basis != offer.basis:
            raise StaleStateVersion("Review the original and destination again")
        if isinstance(source, PairedSource):
            if not svc.link_service:
                raise CapabilityError("Link unavailable")
            paired = call["detail"]["operation"]["paired"]
            await route(repo, owner, paired)
            if not await _has_directory(repo, owner, paired, lock=True):
                return offer.model_copy(update={"status": "needs_directory"})
        claimed = await repo.claim_original(owner, offer)
        claim = await repo.original_receipt(owner, action)
        if not claim or claim.basis != offer.basis:
            raise IdempotencyConflict("Use the original file receipt")
        if not claimed:
            return claim

    if claim.approved_at is None or claim.expires_at is None:
        return await _finish(svc, owner, claim, "unknown")

    async def authorize() -> None:
        async with repo.transaction(independent=True):
            current = await repo.original_receipt(owner, action, lock=True)
            if not current or current != claim or await _invalid(svc, owner, current):
                raise CapabilityError("Download is no longer authorized")
            if isinstance(source, PairedSource):
                try:
                    paired = call["detail"]["operation"]["paired"]
                    await route(repo, owner, paired)
                    if not await _has_directory(repo, owner, paired):
                        raise CapabilityError(
                            "No directory allowed on the paired device"
                        )
                except WorkbenchError as exc:
                    raise CapabilityError("Link unavailable") from exc

    try:
        if isinstance(source, PairedSource):
            if svc.link_service is None:
                raise CapabilityError("Link unavailable")
            raw = await _paired_original(svc.link_service, source, claim, authorize)
        else:
            if svc.browser_executor is None:
                raise CapabilityError("Browser unavailable")
            reader = svc.browser_executor.documents(source, claim.target.key)
            raw = await reader.original(claim.target.file, authorize)
        sealed = seal_input(svc.cipher, claim.basis, claim.target.file, raw)
    except CapabilityOutcomeUnknown:
        return await _finish(svc, owner, claim, "unknown")
    except CapabilityError:
        return await _finish(svc, owner, claim, "failed")
    return await _finish(svc, owner, claim, "staged", sealed=sealed)


async def _paired_original(
    service: OriginalCollector,
    source: PairedSource,
    claim: OriginalReceipt,
    authorize: Callable[[], Awaitable[None]],
) -> bytes:
    target = claim.target
    if claim.approved_at is None or target.retention_minutes != RETENTION_MINUTES:
        raise CapabilityError("Invalid original approval terms")
    issued = int(claim.approved_at.timestamp())
    try:
        request = PickOriginal(
            request=source.request,
            receipt_digest=source.receipt_digest,
            file=target.file,
            basis=claim.basis,
            workspace=str(target.workspace),
            workspace_revision=str(target.workspace_revision),
            purpose=target.purpose,
            retention_minutes=RETENTION_MINUTES,
            issued=issued,
            expires=issued + 45,
        )
    except ValueError:
        raise CapabilityError("Invalid Link handoff") from None
    try:
        return await service.collect_original(request, authorize)
    except CapabilityError:
        raise
    except AgentRefused:
        raise CapabilityError("No file released") from None
    except (WorkbenchError, ValueError, OSError):
        raise CapabilityOutcomeUnknown("Check the original file receipt") from None


async def available(
    svc: Capabilities, owner: str, after: UUID | None
) -> AvailableOriginals:
    async with svc.repo.transaction():
        limit = 12
        rows = await svc.repo.available_originals(owner, after, limit + 1)
        items = [
            row.pin() for row in rows[:limit] if not await _invalid(svc, owner, row)
        ]
        return AvailableOriginals(
            items=items,
            after=rows[limit - 1].target.call_id if len(rows) > limit else None,
        )


async def review(
    svc: Capabilities,
    owner: str,
    refs: list[OriginalRef],
    sandbox: dict[str, Any],
    arguments: dict[str, Any],
    *,
    task_id: UUID | str | None = None,
    lock: bool = True,
) -> list[OriginalPin]:
    """Lock in one order for competing reviews. No plaintext is needed here."""
    from app.domain.workbench.script_io import validate_manifest

    pins = []
    for ref in sorted(refs, key=lambda r: r.call_id):
        receipt = await svc.repo.original_receipt(owner, ref.call_id, lock=lock)
        if (
            not receipt
            or receipt.status != "staged"
            or receipt.basis != ref.basis
            or receipt.target.call_id != ref.call_id
            or str(receipt.trial_task_id) != str(task_id)
            or str(receipt.target.workspace) != str(sandbox["id"])
            or str(receipt.target.workspace_revision)
            != str(sandbox["provision_revision"])
            or await _invalid(svc, owner, receipt)
        ):
            raise CapabilityError("Check the original permission and workspace")
        pins.append(receipt.pin())
    if pins:
        validate_manifest(arguments, pins)
    return pins


async def formal_selection(
    svc: Capabilities,
    owner: str,
    files: Sequence[ProgramOriginalRef],
    arguments: dict[str, Any],
) -> tuple[OriginalPin, ...]:
    if not files:
        return ()
    from app.application.workbench.source_tasks import trial_sandbox

    sandbox = await trial_sandbox(svc.repo, owner, lock=True)
    refs = [OriginalRef(call_id=file.call_id, basis=file.basis) for file in files]
    return tuple(await review(svc, owner, refs, sandbox, arguments))


async def formal_receipts(
    repo: WorkbenchStore,
    task: dict[str, Any],
    request: FormalMethodExecutionRequest,
    case_id: str,
    repetition: int,
) -> list[dict[str, Any]]:
    from app.domain.workbench.formal_execution import snapshot_for_task

    snapshot = snapshot_for_task(task)
    if (
        snapshot.run_id != request.run_id
        or snapshot.case_id != case_id
        or snapshot.repetition != repetition
        or not snapshot.matches_originals(request.execution)
    ):
        raise NotFound("Original assignment changed")
    rows = await history(
        repo, str(task["owner_actor_id"]), task["id"], snapshot.originals
    )
    return [
        dict(
            row.program_file(),
            program_received_at=row.program_received_at,
            cleared_at=row.cleared_at,
        )
        for row in rows
    ]


async def assign(
    repo: WorkbenchStore, owner: str, task_id: str | UUID, pins: Sequence[OriginalPin]
) -> None:
    for pin in pins:
        if not await repo.assign_original(owner, task_id, pin):
            raise StaleStateVersion("Original already assigned or unavailable")


async def check_assignment(
    svc: Capabilities,
    owner: str,
    task_id: str | UUID,
    pins: Sequence[OriginalPin],
    sandbox: dict[str, Any],
    arguments: dict[str, Any],
    *,
    lock: bool = True,
) -> None:
    current = await review(
        svc,
        owner,
        [o.reference() for o in pins],
        sandbox,
        arguments,
        task_id=task_id,
        lock=lock,
    )
    if current != list(pins):
        raise CapabilityError("Original manifest changed")


async def check_formal_assignment(
    svc: Capabilities,
    owner: str,
    task_id: str | UUID,
    snapshot: FormalTaskSnapshot,
    arguments: dict[str, Any],
    *,
    preview: bool = False,
) -> None:
    from app.application.workbench.source_tasks import trial_sandbox

    if snapshot.originals:
        sandbox = await trial_sandbox(svc.repo, owner)
        await check_assignment(
            svc,
            owner,
            task_id,
            snapshot.originals,
            sandbox,
            arguments,
            lock=not preview,
        )


async def inputs(
    svc: Capabilities, owner: str, task_id: str | UUID, pins: Sequence[OriginalPin]
) -> list[dict[str, str]]:
    result = []
    for pin in pins:
        blob = await svc.repo.sealed_input(owner, task_id, pin)
        if not blob:
            raise CapabilityError("Original is no longer available")
        result.append(open_input(svc.cipher, pin, blob))
    return result


async def history(
    repo: WorkbenchStore, owner: str, task_id: str | UUID, pins: Sequence[OriginalPin]
) -> list[TrialOriginal]:
    if not pins:
        return []
    records = await repo.trial_originals(owner, task_id)
    if len(records) != len(pins):
        raise NotFound("Incomplete trial manifest")
    result = []
    for row, pin in zip(records, pins, strict=True):
        if (
            row.target != pin.target
            or row.basis != pin.basis
            or row.expires_at != pin.expires_at
        ):
            raise NotFound("Invalid trial manifest")
        result.append(
            TrialOriginal(
                **pin.model_dump(),
                program_received_at=row.program_received_at,
                cleared_at=row.cleared_at,
            )
        )
    return result


async def settle_originals(
    repo: WorkbenchStore,
    owner: str,
    task_id: str | UUID,
    job: ProgramJob | None,
    result: dict[str, Any] | None,
) -> None:
    """Clear once. Only attest exact rows from the pinned job, even on partial delivery."""
    from app.domain.workbench.program_execution import validate_program_environment
    from app.domain.workbench.script_contract_generated import ScriptResult

    received = []
    if result and job:
        try:
            validate_program_environment(result, job.source, job.image)
            actual = ScriptResult.model_validate(result).received_inputs
        except ValueError:
            pass
        else:
            received = [
                o.target.call_id for o in job.originals if o.expected() in actual
            ]
    await repo.release_trial_originals(owner, task_id, received)


async def cleanup(svc: Capabilities) -> None:
    repo = svc.repo
    async with repo.transaction(independent=True):
        pending = await repo.originals_to_check()
    for actor, action in pending:
        owner = str(actor)
        async with repo.transaction(independent=True):
            receipt = await repo.original_receipt(owner, action, lock=True)
            if not receipt:
                continue
            status = await _invalid(svc, owner, receipt)
            if not status and receipt.status == "staged" and receipt.trial_task_id:
                from app.domain.workbench.states import TASK_TERMINAL

                task = await repo.get_task(
                    str(receipt.trial_task_id), owner_actor_id=owner
                )
                if task["state"] in TASK_TERMINAL or task.get("cancel_requested_at"):
                    status = "discarded"
            if status:
                await repo.update_original(owner, receipt, status)
