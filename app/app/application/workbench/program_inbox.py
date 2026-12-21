"""Owner-confirmed downloads from original workbench lookups. Never retry a claim."""

from datetime import UTC, datetime, timedelta

from app.application.workbench.call_policy import authorize_operation
from app.application.workbench.tool_registry import registered_call
from app.domain.workbench.browser_operations import FileListing
from app.domain.workbench.call_approval import action_digest
from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityOutcomeUnknown,
    digest,
)
from app.domain.workbench.errors import (
    IdempotencyConflict,
    NotFound,
    StaleStateVersion,
    WorkbenchError,
)
from app.domain.workbench.formal_method_generated import FileManifestFields
from app.domain.workbench.program_inbox import (
    RETENTION_MINUTES,
    AvailableOriginals,
    OriginalPin,
    OriginalReceipt,
    OriginalRef,
    OriginalTarget,
    TrialOriginal,
    open_input,
    seal_input,
)


async def _source(svc, owner, call):
    from app.application.workbench.source_tasks import trial_sandbox

    decision = call.get("business_decision") or {}
    intent = call["detail"]
    operation = intent.get("operation") or {}
    sid = call["session_id"]
    steps = call.get("browser_steps") or []
    result = intent.get("result") or {}
    if (
        call["status"] != "succeeded"
        or call.get("kind") != "tool"
        or not call.get("interaction_id")
        or decision.get("status") != "consumed"
        or decision.get("choice") != "accept"
        or not decision.get("answer_id")
        or call.get("connection_id") != call.get("source_asset_id")
        or call.get("task_id")
        or call.get("parent_call_id")
        or not call.get("connection_id")
        or intent.get("method")
        or intent.get("execution_kind")
        or not operation.get("browser")
        or intent.get("skill_basis")
        or (intent.get("invocation") or {}).get("session_id") != sid
        or call["digest"] != action_digest(intent)
        or result.get("isError") is not False
        or not steps
        or steps[-1]["event"] != "verified"
        or not steps[-1].get("proof")
    ):
        raise NotFound("Verified original not found")
    end = steps[-1]
    proof = {
        e["event"]: e.get("proof")
        for e in steps
        if e["generation"] == end["generation"] and e["step"] in (3, 4)
    }
    if not proof.get("response") or proof.get("verify") != end["proof"]:
        raise NotFound("Missing page verification")
    selected = await svc.repo.capability_runtime_by_session(sid)
    if (
        not selected
        or str(selected["owner_actor_id"]) != owner
        or selected["revision"] != intent["selection_revision"]
    ):
        raise CapabilityError("Original operation selection changed")
    asset = await svc.repo.capability_asset(owner, call["connection_id"])
    if (
        asset["status"] != "active"
        or asset["revision"] != intent["revision"]
        or asset["detail"]["auth"] != "none"
    ):
        raise CapabilityError("Original connection changed")
    registered = registered_call(asset, intent)
    policy = authorize_operation(
        registered,
        intent["arguments"],
        operations=svc.operations,
        operation_digest=operation.get("policy_digest"),
        paired=asset["detail"].get("paired"),
    )
    binding = svc.operations.require(registered).browser
    if (
        not policy.requires_approval
        or policy.operation != operation
        or not binding
        or not isinstance(binding.form.format, FileManifestFields)
        or registered.descriptor_digest != call["registration_digest"]
    ):
        raise CapabilityError("File operation is no longer approved")
    key = binding.key(intent["arguments"])
    data = result.get("structuredContent")
    if (
        not isinstance(data, dict)
        or data.get(binding.argument_field) != key
        or set(data) != {binding.argument_field, binding.result_field}
    ):
        raise CapabilityError("Invalid source evidence")
    try:
        file = FileListing.model_validate(data[binding.result_field])
    except ValueError:
        raise CapabilityError("Unverified file listing") from None
    if not svc.cipher or not svc.browser_executor:
        raise CapabilityError("Temporary storage is unavailable")
    sandbox = await trial_sandbox(svc.repo, owner)
    target = OriginalTarget(
        call_id=call["id"],
        session_id=sid,
        site=binding.form.entry,
        path=binding.form.format.path,
        key=key,
        file=file,
        workspace=sandbox["id"],
        workspace_revision=sandbox["provision_revision"],
        purpose="personal_program_trial",
        retention_minutes=RETENTION_MINUTES,
    )
    basis = digest(
        [
            "program-input",
            owner,
            call["digest"],
            str(call["interaction_id"]),
            decision["answer_id"],
            end["generation"],
            proof,
            target.model_dump(mode="json"),
        ]
    )
    return OriginalReceipt(status="available", target=target, basis=basis), binding.form


async def _visible(repo, owner, sid, action):
    await repo.get_session(str(sid), owner_actor_id=owner, visible_only=True)
    call = await repo.capability_call(owner, str(action))
    if call["session_id"] != str(sid):
        raise NotFound("Original not found in this session")
    return call


async def _invalid(svc, owner, receipt):
    if receipt.status not in ("requesting", "staged"):
        return None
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
        current, _ = await _source(svc, owner, call)
        if current.basis == receipt.basis and current.target == receipt.target:
            return None
    except WorkbenchError:
        pass
    return "revoked"


async def inspect(svc, owner, sid, action):
    async with svc.repo.transaction():
        call = await _visible(svc.repo, owner, sid, action)
        receipt = await svc.repo.original_receipt(owner, action)
        if not receipt:
            offer, _ = await _source(svc, owner, call)
            return offer
        if status := await _invalid(svc, owner, receipt):
            # GET does not write. Cleanup is confirmed only by cleared_at.
            return receipt.model_copy(update={"status": status})
        return receipt


async def _finish(svc, owner, claim, status, *, sealed=None):
    repo = svc.repo
    async with repo.transaction(independent=True):
        current = await repo.original_receipt(owner, claim.target.call_id, lock=True)
        if current.status != "requesting":
            return current
        if reason := await _invalid(svc, owner, current):
            status, sealed = reason, None
        saved = await repo.update_original(owner, current, status, sealed=sealed)
        if not saved:
            # Expiry at the UPDATE boundary also prevents retaining a late file.
            saved = await repo.update_original(owner, current, "expired")
        return saved


async def decide(svc, owner, sid, action, decision):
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
                    return await repo.update_original(owner, previous, status)
            return previous
        if decision.action != "download":
            raise NotFound("File receipt not found")
        offer, form = await _source(svc, owner, call)
        if decision.basis != offer.basis:
            raise StaleStateVersion("Review the original and destination again")
        claimed = await repo.claim_original(owner, offer)
        claim = await repo.original_receipt(owner, action)
        if not claim or claim.basis != offer.basis:
            raise IdempotencyConflict("Use the original file receipt")
        if not claimed:
            return claim

    async def authorize():
        async with repo.transaction(independent=True):
            current = await repo.original_receipt(owner, action, lock=True)
            if current != claim or await _invalid(svc, owner, current):
                raise CapabilityError("Download is no longer authorized")

    try:
        reader = svc.browser_executor.documents(form, claim.target.key)
        raw = await reader.original(claim.target.file, authorize)
        sealed = seal_input(svc.cipher, claim.basis, claim.target.file, raw)
    except CapabilityOutcomeUnknown:
        return await _finish(svc, owner, claim, "unknown")
    except CapabilityError:
        return await _finish(svc, owner, claim, "failed")
    return await _finish(svc, owner, claim, "staged", sealed=sealed)


async def available(svc, owner, after):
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
    svc, owner, refs: list[OriginalRef], sandbox, arguments, *, task_id=None
):
    """Lock in one order for competing reviews. No plaintext is needed here."""
    from app.domain.workbench.script_io import validate_manifest

    pins = []
    for ref in sorted(refs, key=lambda r: r.call_id):
        receipt = await svc.repo.original_receipt(owner, ref.call_id, lock=True)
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


async def check_assignment(svc, owner, task_id, trial, sandbox, arguments):
    current = await review(
        svc,
        owner,
        [o.reference() for o in trial.originals],
        sandbox,
        arguments,
        task_id=task_id,
    )
    if current != trial.originals:
        raise CapabilityError("Original manifest changed")


async def inputs(svc, owner, task_id, pins: list[OriginalPin]):
    result = []
    for pin in pins:
        blob = await svc.repo.sealed_input(owner, task_id, pin)
        if not blob:
            raise CapabilityError("Original is no longer available")
        result.append(open_input(svc.cipher, pin, blob))
    return result


async def history(repo, owner, task_id, pins):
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


async def settle_originals(repo, owner, call, result):
    """Clear once. Only attest exact rows from the pinned job, even on partial delivery."""
    from app.domain.workbench.program_execution import validate_program_environment
    from app.domain.workbench.script_contract_generated import ScriptResult
    from app.domain.workbench.source_tasks import SourceTask

    task_id = call["task_id"]
    task = await repo.get_task(str(task_id), owner_actor_id=owner)
    try:
        snap = SourceTask.load(task)
    except CapabilityError:
        # A corrupt approval can never attest delivery or roll back the job's meter.
        await repo.release_trial_originals(owner, task_id, [])
        return
    if not snap.trial or not snap.trial.originals:
        return
    received = []
    if result and snap.matches_script_call(task, call):
        try:
            validate_program_environment(result, snap.source, snap.program_image)
            actual = ScriptResult.model_validate(result).received_inputs
        except ValueError:
            pass
        else:
            received = [
                o.target.call_id for o in snap.trial.originals if o.expected() in actual
            ]
    await repo.release_trial_originals(owner, task_id, received)


async def cleanup(svc):
    repo = svc.repo
    async with repo.transaction(independent=True):
        pending = await repo.originals_to_check()
    for actor, action in pending:
        owner = str(actor)
        async with repo.transaction(independent=True):
            receipt = await repo.original_receipt(owner, action, lock=True)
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
