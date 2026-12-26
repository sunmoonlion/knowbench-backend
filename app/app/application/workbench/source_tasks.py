"""Admit isolated samples and execute the exact approved program revision."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from jsonschema.exceptions import ValidationError as JsonSchemaValidationError

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench import program_inbox, script_preparation
from app.application.workbench.formal_orchestration_execution import save_step_output
from app.application.workbench.ledger import Ledger
from app.application.workbench.program_drafts import candidate
from app.application.workbench.program_environment_requests import pinned_image
from app.application.workbench.script_budget import check_reservation, reserve
from app.domain.workbench.ai_roles import NO_AI
from app.domain.workbench.capabilities import (
    CapabilityError,
    digest,
)
from app.domain.workbench.errors import (
    IdempotencyConflict,
    StaleStateVersion,
    WorkbenchError,
)
from app.domain.workbench.method_capabilities import ProgramPin
from app.domain.workbench.models import HandoverRequest
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.program_drafts import DraftSource, DraftTarget, ProgramSource
from app.domain.workbench.program_execution import (
    admit_program_input,
    program_input,
    program_outputs,
)
from app.domain.workbench.program_inbox import OriginalRef
from app.domain.workbench.registry_sources import (
    RegisteredSource,
    SourceDraft,
    SourceRevision,
)
from app.domain.workbench.script_contract_generated import ProgramImage
from app.domain.workbench.script_pricing import ScriptQuote
from app.domain.workbench.source_tasks import (
    PROGRAM_TRIAL,
    DraftApproval,
    DraftSample,
    InvalidExpectation,
    InvalidTrialInput,
    SourceTask,
    TrialApproval,
    TrialOffer,
    TrialSample,
    TrialScope,
    TrialUnavailable,
    trial_target,
)
from app.domain.workbench.states import (
    ATTEMPT_TERMINAL,
    TASK_TERMINAL,
    AttemptState,
    TaskState,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities
    from app.application.workbench.collaboration_runtime import AgentDefinition


@dataclass(frozen=True)
class _TrialProgram:
    source: ProgramSource
    epoch: int
    image: ProgramImage | None = None
    draft: SourceDraft | None = None
    license_basis: str | None = None


@dataclass(frozen=True)
class _TrialPlan:
    offer: TrialOffer
    sandbox: dict[str, Any]
    program: _TrialProgram
    quote: ScriptQuote
    definition: AgentDefinition


async def resolve(
    repo: WorkbenchStore, owner: str, ref: ProgramPin | ProgramTarget | RegisteredSource
) -> RegisteredSource:
    return await repo.source_metadata(owner, ref.source_id, ref.version, ref.digest)


async def _trial_program(
    svc: Capabilities,
    owner: str,
    ref: ProgramTarget | RegisteredSource | DraftTarget,
    *,
    entry_key: str | None,
    workdraft: UUID | None = None,
) -> _TrialProgram:
    repo = svc.repo
    if isinstance(ref, DraftTarget):
        source, program, epoch = await candidate(
            repo, owner, ref.draft_id, ref.revision, ref.stamp, workdraft=workdraft
        )
        if source.digest != ref.digest:
            raise StaleStateVersion("The saved candidate does not match the trial")
        if not source.program_contract.environment.is_baseline():
            raise TrialUnavailable(
                "A draft cannot use a registered version's environment grant"
            )
        return _TrialProgram(source, epoch, draft=program)
    from app.application.workbench import platform_programs

    edition = await platform_programs.resolve(
        svc.formal_sources,
        await repo.subject_of_actor(owner),
        ref.source_id,
        ref.version,
        ref.digest,
        action="trial",
    )
    if edition:
        source = edition.source
        if (
            source.program_contract
            and source.program_contract.alternatives
            and entry_key != edition.license.source.entry
        ):
            raise TrialUnavailable("The entry is not available under this license")
        if (
            not source.program_contract
            or not source.program_contract.environment.is_baseline()
        ):
            raise TrialUnavailable("The licensed execution environment is unavailable")
        return _TrialProgram(source, edition.epoch, license_basis=edition.license.basis)
    source = await resolve(repo, owner, ref)
    if source.kind != "script" or not source.program_contract:
        raise CapabilityError("Only an active program can start a trial")
    image = await pinned_image(svc, owner, owner, source)
    return _TrialProgram(source, await repo.program_epoch(owner, source), image=image)


def script_quote(svc: Capabilities) -> ScriptQuote:
    tariff = svc.operations.script_tariff
    if (
        svc.script_executor is None
        or tariff is None
        or svc.script_executor.url.rstrip("/") != tariff.provisioner_url.rstrip("/")
    ):
        raise CapabilityError("The priced isolated script executor is unavailable")
    return tariff.quote()


async def trial_sandbox(
    repo: WorkbenchStore, owner: str, *, lock: bool = False
) -> dict[str, Any]:
    sandbox = await repo.current_sandbox(owner, for_update=lock)
    if not sandbox or sandbox["status"] not in ("ready", "registered"):
        raise TrialUnavailable("Check the original sandbox before approving a trial")
    if sandbox["provisioned"]:
        identity = await repo.get_relay_identity(owner)
        if not identity or sandbox["relay_user"] != identity["relay_user"]:
            raise TrialUnavailable("Verify the original sandbox binding")
    return sandbox


def _original_refs(body: TrialSample | DraftSample) -> list[OriginalRef]:
    if isinstance(body, DraftTarget):
        return []
    return sorted(body.originals, key=lambda r: r.call_id)


async def _plan(
    svc: Capabilities,
    owner: str,
    body: TrialSample | DraftSample,
    *,
    workdraft: UUID | None = None,
) -> _TrialPlan:
    from app.application.workbench.collaboration_runtime import runtime
    from app.domain.workbench.tool_schema import schema_validator

    repo = svc.repo
    program = await _trial_program(
        svc, owner, body, entry_key=body.entry_key, workdraft=workdraft
    )
    source, image = program.source, program.image
    if not source.program_contract:
        raise TrialUnavailable("Program contract is unavailable")
    if body.entry_key is not None and not source.program_contract.alternatives:
        raise InvalidTrialInput("A single-entry trial is pinned by its version")
    quote = script_quote(svc)
    try:
        admit_program_input(source, body.arguments, image, entry_key=body.entry_key)
    except CapabilityError as exc:
        raise InvalidTrialInput("Sample does not satisfy the input contract") from exc
    if body.expected is not None:
        try:
            schema_validator(
                source.program_contract.output_schema, program=True
            ).validate(body.expected)
        except JsonSchemaValidationError as exc:
            raise InvalidExpectation(
                "Expected values must satisfy the return contract"
            ) from exc
    sandbox = await trial_sandbox(repo, owner, lock=True)
    if Decimal(quote["maximum"]) <= 0:
        raise TrialUnavailable("Check the execution limit before authorizing")
    originals = await program_inbox.review(
        svc, owner, _original_refs(body), sandbox, body.arguments
    )
    definition = runtime.select()
    basis = digest(
        [
            PROGRAM_TRIAL,
            str(owner),
            str(body.trial_id),
            str(sandbox["id"]),
            str(sandbox["provision_revision"]),
            definition.definition_id,
            definition.version,
            source.model_dump(mode="json"),
            *([{"entry_key": body.entry_key}] if body.entry_key else []),
            *([program.license_basis] if program.license_basis else []),
            program.epoch,
            image.model_dump(mode="json") if image else None,
            body.arguments,
            body.expected,
            *([[o.model_dump(mode="json") for o in originals]] if originals else []),
            quote,
        ]
    )
    offer = TrialOffer(
        entry_key=body.entry_key,
        originals=originals,
        trial_id=body.trial_id,
        basis=basis,
        program_epoch=program.epoch,
        maximum=quote["maximum"],
        maximum_seconds=quote["maximum_seconds"],
        per_container_second=quote["per_container_second"],
        currency=quote["currency"],
        payment=quote["payment"],
        environment=quote["environment"],
        revision=quote["revision"],
    )
    return _TrialPlan(offer, sandbox, program, quote, definition)


async def preview(
    svc: Capabilities,
    owner: str,
    body: TrialSample | DraftSample,
    *,
    workdraft: UUID | None = None,
) -> TrialOffer:
    async with svc.repo.transaction():
        return (await _plan(svc, owner, body, workdraft=workdraft)).offer


async def submit(
    svc: Capabilities,
    owner: str,
    body: TrialApproval | DraftApproval,
    *,
    workdraft: UUID | None = None,
) -> str:
    repo = svc.repo
    operation = str(body.trial_id)
    async with repo.transaction(independent=True):
        await repo.lock_program_operation(owner, operation)
        prior = await repo.find_task_by_idempotency(
            tenant="default",
            owner_actor_id=owner,
            profile_id=PROGRAM_TRIAL,
            idempotency_key=operation,
        )
        if prior:
            if (
                isinstance(body, DraftTarget)
                and await repo.draft_scope(owner, body.draft_id) != workdraft
            ):
                raise IdempotencyConflict("Check the original draft")
            original = SourceTask.load(prior)
            if (
                not original.trial
                or original.trial.basis != body.basis
                or original.entry_key != body.entry_key
                or [o.reference() for o in original.trial.originals]
                != _original_refs(body)
                or trial_target(original.source) != trial_target(body)
                or digest(original.arguments) != digest(body.arguments)
                or digest(original.trial.expected) != digest(body.expected)
            ):
                raise IdempotencyConflict("Check the original program trial")
            return str(prior["id"])
        try:
            plan = await _plan(svc, owner, body, workdraft=workdraft)
            offer, sandbox = plan.offer, plan.sandbox
        except CapabilityError as exc:
            # No task exists yet. The browser can safely retain the sample and
            # request a fresh review instead of searching for a lost receipt.
            raise StaleStateVersion("Trial terms changed before approval") from exc
        if offer.basis != body.basis:
            raise StaleStateVersion("Check the program, sample and price again")
        sid = await repo.create_session(
            owner_actor_id=owner,
            environment_id=None,
            sandbox_id=str(sandbox["id"]),
            project_root=None,
            agent_target=plan.definition.definition_id,
            kind="chat",
            origin=PROGRAM_TRIAL,
        )
        snap = SourceTask(
            owner=UUID(owner),
            session_id=UUID(sid),
            source=plan.program.source,
            program_epoch=offer.program_epoch,
            program_image=plan.program.image,
            arguments=body.arguments,
            budget_limit=Decimal(offer.maximum),
            quote=dict(plan.quote),
            trial=TrialScope(
                platform_basis=plan.program.license_basis,
                entry_key=body.entry_key,
                originals=offer.originals,
                trial_id=body.trial_id,
                sandbox=sandbox["id"],
                revision=sandbox["provision_revision"],
                expected=body.expected,
                basis=body.basis,
            ),
        )
        made = await Ledger(repo).handover(
            HandoverRequest(
                idempotency_key=operation,
                session_id=sid,
                profile_id=PROGRAM_TRIAL,
                original_input=snap.approved_input(),
                budget_limit=snap.budget_limit,
                budget_currency=offer.currency,
            ),
            owner_actor_id=owner,
            snapshot=snap,
        )
        if not made["created"]:
            raise IdempotencyConflict("Trial already exists")
        await program_inbox.assign(repo, owner, made["task_id"], offer.originals)
        await repo.enqueue_command(
            session_id=sid,
            sandbox_id=str(sandbox["id"]),
            kind="task.drive",
            payload={"task_id": made["task_id"]},
        )
        return made["task_id"]


async def _active_program(
    svc: Capabilities, owner: str, task: dict[str, Any], *, collecting: bool = False
) -> tuple[SourceTask, TrialScope | None, SourceDraft | None]:
    repo = svc.repo
    snap = SourceTask.load(task)
    if snap.turn:
        from app.application.workbench import turn_programs

        await repo.get_session(
            str(snap.session_id), owner_actor_id=owner, for_update=True
        )
        call = await repo.capability_call(owner, str(snap.turn.call_id), lock=True)
        if (
            task.get("cancel_requested_at")
            or task["state"] in TASK_TERMINAL
            or digest(task["original_input"]["input"]) != digest(snap.approved_input())
            or (await turn_programs.check(svc, owner, call, accepted=True)) != snap
        ):
            raise CapabilityError("This program no longer belongs to the approved turn")
        return snap, None, None
    if snap.trial is None:
        raise CapabilityError("Retired direct tasks cannot start a program")
    session = await repo.get_session(str(snap.session_id), owner_actor_id=owner)
    if (
        str(snap.owner) != owner
        or task.get("cancel_requested_at")
        or task["state"] in TASK_TERMINAL
        or session["wheel"] != "runtime"
        or str(session["active_task_id"]) != str(task["id"])
        or digest(task["original_input"]["input"]) != digest(snap.approved_input())
    ):
        raise CapabilityError("Registered source task approval is no longer active")
    sandbox = await trial_sandbox(repo, owner)
    if (
        session["origin"] != PROGRAM_TRIAL
        or str(session["sandbox_id"]) != str(snap.trial.sandbox)
        or str(sandbox["provision_revision"]) != str(snap.trial.revision)
        or str(sandbox["id"]) != str(snap.trial.sandbox)
    ):
        raise CapabilityError("The trial sandbox changed")
    if snap.trial.originals:
        await program_inbox.check_assignment(
            svc, owner, task["id"], snap.trial.originals, sandbox, snap.arguments
        )
    if collecting and isinstance(snap.source, DraftSource):
        # A late result belongs to the approved trial even after editing or
        # registration. Never reload executable bytes here. Revocation still wins.
        origin = snap.source.origin
        epoch = await repo.program_epoch(owner, origin) if origin else 0
        if epoch != snap.program_epoch:
            raise CapabilityError("The original program was suspended")
        return snap, snap.trial, None
    scope = (
        await repo.draft_scope(owner, snap.source.draft_id)
        if isinstance(snap.source, DraftSource)
        else None
    )
    program = await _trial_program(
        svc, owner, snap.source, entry_key=snap.entry_key, workdraft=scope
    )
    if program.license_basis != snap.trial.platform_basis:
        raise CapabilityError("Program license changed after approval")
    if program.epoch != snap.program_epoch:
        raise CapabilityError("The confirmed program was suspended")
    if program.image != snap.program_image:
        raise CapabilityError("Approved program environment changed")
    if digest(program.source.model_dump(mode="json")) != digest(
        snap.source.model_dump(mode="json")
    ):
        raise CapabilityError("Registered source metadata changed")
    return snap, snap.trial, program.draft


async def check_script_call(
    svc: Capabilities, owner: str, call: dict[str, Any], *, collecting: bool = False
) -> tuple[SourceTask, SourceDraft | None]:
    repo = svc.repo
    task = await repo.get_task(
        str(call["task_id"]), owner_actor_id=owner, for_update=True
    )
    attempt = await repo.get_attempt(str(call["attempt_id"]), for_update=True)
    snap, _, program = await _active_program(svc, owner, task, collecting=collecting)
    if (
        not snap.matches_script_call(task, call)
        or str(attempt["task_id"]) != str(task["id"])
        or task["state"] != TaskState.RUNNING
        or str(task["active_attempt_id"]) != str(attempt["id"])
        or attempt["status"] != AttemptState.RUNNING
        or (attempt["refs"] or {}).get("capability_call_id") != str(call["id"])
        or str(call["session_id"]) != str(snap.session_id)
        or call["status"] != "dispatching"
        or (call["detail"].get("result") or {}).get("stop_requested")
        or script_quote(svc) != snap.quote
    ):
        raise CapabilityError(
            "Script execution no longer matches its approved source and tariff"
        )
    await check_reservation(repo, task, call, collecting=collecting)
    return snap, program


async def finish_script(
    repo: WorkbenchStore,
    task: dict[str, Any],
    attempt: dict[str, Any],
    call: dict[str, Any],
) -> None:
    result = call["detail"].get("result") or {}
    outputs = None
    if call["status"] == "succeeded":
        try:
            snap = SourceTask.load(task)
            if snap.trial and snap.trial.originals:
                from app.domain.workbench.script_io import program_input_receipt

                program_input_receipt(result, snap.arguments, snap.trial.originals)
            outputs = program_outputs(
                result, snap.source, snap.program_image, entry_key=snap.entry_key
            )
        except (WorkbenchError, ValueError, JsonSchemaValidationError):
            outputs = None
    artifacts = []
    if outputs is not None:
        artifacts.append(
            await save_step_output(
                repo, str(task["id"]), str(attempt["id"]), "registry-result", outputs
            )
        )
    ledger = Ledger(repo)
    await ledger.attempt_transition(
        str(attempt["id"]),
        AttemptState.COMPLETED if artifacts else AttemptState.FAILED,
        output_artifacts=artifacts,
        retryable=False,
    )
    await ledger.transition(
        str(task["id"]),
        TaskState.SUCCEEDED if artifacts else TaskState.FAILED,
        reason={"source_call": str(call["id"]), "call_status": call["status"]},
    )


async def drive_script(svc: Capabilities, task_id: str) -> None:
    repo = svc.repo
    ledger = Ledger(repo)
    async with repo.transaction():
        task = await repo.get_task(task_id, for_update=True)
        if task["state"] in TASK_TERMINAL or task["original_input"][
            "client_context"
        ].get("queued_behind"):
            return
        owner = str(task["owner_actor_id"])
        if task.get("cancel_requested_at"):
            await ledger.request_cancel(
                task_id, control="runtime", owner_actor_id=owner
            )
            return
        if task.get("active_attempt_id"):
            # A pre-retirement model turn can only receive its original usage receipt.
            if task["pack_snapshot"]["source"]["kind"] != "script":
                return
            attempt = await repo.get_attempt(
                str(task["active_attempt_id"]), for_update=True
            )
            call = await repo.capability_call(
                owner, attempt["refs"]["capability_call_id"], lock=True
            )
            if (
                call["status"] not in ("pending_dispatch", "dispatching")
                and attempt["status"] not in ATTEMPT_TERMINAL
            ):
                await finish_script(repo, task, attempt, call)
            return
        if task["state"] == TaskState.RECEIVED:
            await ledger.transition(task_id, TaskState.VALIDATING)
        try:
            snap, trial, _ = await _active_program(svc, owner, task)
            if script_quote(svc) != snap.quote:
                raise CapabilityError(
                    "Script executor or quote changed before dispatch"
                )
        except (WorkbenchError, ValueError):
            from app.domain.workbench.source_tasks import PROGRAM_TURN

            if task["pack_source"] == PROGRAM_TURN:
                await repo.reject_unstarted_program(owner, task)
            await ledger.transition(
                task_id,
                TaskState.REJECTED
                if task["state"] in (TaskState.RECEIVED, TaskState.VALIDATING)
                else TaskState.FAILED,
                reason={"code": "source_authority_changed"},
            )
            return
        if task["state"] in (TaskState.RECEIVED, TaskState.VALIDATING):
            await ledger.transition(task_id, TaskState.QUEUED)
        cid = str(snap.turn.call_id) if snap.turn else str(uuid4())
        opened = await ledger.open_attempt(
            task_id,
            human_role="not_required",
            ai_role=NO_AI,
            step_id="direct",
            step_version=snap.source.digest.removeprefix("sha256:"),
            meta={
                "capability_call_id": cid,
                **(
                    {"program_trial_id": str(trial.trial_id)}
                    if trial
                    else {"conversation_program_id": cid}
                ),
            },
        )
        aid = opened["attempt_id"]
        await ledger.attempt_transition(aid, AttemptState.RUNNING)
        if snap.turn:
            await repo.bind_program_attempt(owner, task, aid, cid)
            call = await repo.capability_call(owner, cid, lock=True)
        else:
            intent = snap.script_intent(task["pack_digest"])
            call = await repo.add_call(
                dict(
                    id=cid,
                    owner_actor_id=owner,
                    session_id=str(snap.session_id),
                    task_id=task_id,
                    attempt_id=aid,
                    kind="tool",
                    origin="managed",
                    call_key=snap.origin + ":" + task_id,
                    **snap.registration(),
                    digest=digest([task_id, intent]),
                    status="pending_dispatch",
                    detail=intent,
                )
            )
        await reserve(repo, owner, cid, snap.quote)
    await dispatch_script(svc, owner, call)


async def dispatch_script(svc: Capabilities, owner: str, peek: dict[str, Any]) -> None:
    from app.application.workbench.approved_dispatch import record_dispatch
    from app.application.workbench.commission_control import held

    repo = svc.repo
    cid = str(peek["id"])
    if not peek.get("task_id") or not peek.get("attempt_id"):
        return
    async with repo.transaction(independent=True):
        task = await repo.get_task(
            str(peek["task_id"]), owner_actor_id=owner, for_update=True
        )
        call = await repo.capability_call(owner, cid, lock=True)
        intent = call["detail"]
        if (
            call["status"] != "pending_dispatch"
            or script_preparation.deferred(call)
            or not call.get("attempt_id")
            or held(task)
            or task.get("cancel_requested_at")
            or intent.get("execution_kind") != "registry_script"
        ):
            return
        if intent["script_quote"][
            "payment"
        ] == "simulation" and not await repo.funding_ready(cid):
            return
        await record_dispatch(repo, owner, call, "dispatching")
        call["status"] = "dispatching"

    # Only this committed claim may prepare the container.
    async def build() -> dict[str, Any]:
        async with repo.transaction():
            snap, draft = await check_script_call(svc, owner, call)
            revision: SourceRevision | SourceDraft | None = draft
            source = snap.source
            if snap.trial and snap.trial.platform_basis:
                if isinstance(source, DraftSource):
                    raise CapabilityError("A draft cannot use a platform release")
                revision = SourceRevision.from_row(
                    await repo.platform_revision(source, source.release_digest())
                )
                if revision.release_digest() != source.release_digest():
                    raise CapabilityError("Program release changed")
            elif not isinstance(source, DraftSource):
                revision = SourceRevision.from_row(
                    await repo.direct_revision(
                        owner, source.source_id, source.version, source.digest
                    )
                )
            if not revision:
                raise CapabilityError("Trial content is unavailable")
            originals = (
                await program_inbox.inputs(
                    svc, owner, call["task_id"], snap.trial.originals
                )
                if snap.trial
                else []
            )
            return program_input(
                revision,
                snap.arguments,
                snap.program_image,
                originals=originals,
                entry_key=snap.entry_key,
            )

    async def recheck() -> None:
        async with repo.transaction():
            current = await repo.capability_call(owner, cid)
            await check_script_call(svc, owner, current)

    async def uncertain() -> None:
        from app.application.workbench.script_stops import request_stop

        await request_stop(svc, owner, call)

    await script_preparation.launch(
        svc, owner, call, build=build, recheck=recheck, uncertain=uncertain
    )
