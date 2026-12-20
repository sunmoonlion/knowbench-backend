"""Submit and execute owner-confirmed registry revisions in expert sessions."""

from decimal import Decimal
from uuid import uuid4

from jsonschema.exceptions import ValidationError as JsonSchemaValidationError

from app.application.workbench.formal_orchestration_execution import save_step_output
from app.application.workbench.ledger import Ledger
from app.application.workbench.program_environment_requests import pinned_image
from app.application.workbench.script_budget import reserve, settle
from app.domain.workbench.ai_roles import NO_AI
from app.domain.workbench.capabilities import (
    CapabilityError,
    ScriptNotProvisioned,
    digest,
)
from app.domain.workbench.errors import IdempotencyConflict, WorkbenchError
from app.domain.workbench.models import HandoverRequest
from app.domain.workbench.program_execution import (
    program_input,
    program_outputs,
    validate_program_input,
)
from app.domain.workbench.registry_sources import SourceRevision
from app.domain.workbench.source_tasks import (
    PACK_SOURCE,
    SourceTask,
)
from app.domain.workbench.states import (
    ATTEMPT_TERMINAL,
    TASK_TERMINAL,
    AttemptState,
    TaskState,
)


async def resolve(repo, owner, ref):
    return await repo.source_metadata(owner, ref.source_id, ref.version, ref.digest)


def script_quote(svc):
    tariff = svc.operations.script_tariff
    if (
        svc.script_executor is None
        or tariff is None
        or svc.script_executor.url.rstrip("/") != tariff.provisioner_url.rstrip("/")
    ):
        raise CapabilityError("The priced isolated script executor is unavailable")
    return tariff.quote()


async def preview(svc, owner, session_id, body):
    repo = svc.repo
    session = await repo.get_session(str(session_id), owner_actor_id=owner)
    if session["kind"] != "expert" or not session["project_id"]:
        raise CapabilityError(
            "A registered source requires an owned expert project session"
        )
    source = await resolve(repo, owner, body)
    if source.kind != "script":
        raise CapabilityError("Only an active program can start a new source task")
    image = await pinned_image(svc, owner, owner, source)
    quote = script_quote(svc)
    try:
        validate_program_input(source, body.arguments, image)
    except (ValueError, JsonSchemaValidationError) as exc:
        raise CapabilityError(
            "Program arguments do not satisfy the fixed input contract"
        ) from exc
    if Decimal(quote["maximum"]) > body.budget_limit:
        raise CapabilityError("The maximum execution cost exceeds the task budget")
    return SourceTask(
        owner=owner,
        session_id=session_id,
        source=source,
        program_epoch=await repo.program_epoch(owner, source),
        program_image=image,
        arguments=body.arguments,
        budget_limit=body.budget_limit,
        quote=quote,
    )


async def submit(svc, owner, session_id, body):
    repo = svc.repo
    async with repo.transaction():
        await repo.get_session(str(session_id), owner_actor_id=owner, for_update=True)
        prior = await repo.find_task_by_idempotency(
            tenant="default",
            owner_actor_id=owner,
            profile_id=PACK_SOURCE,
            idempotency_key=body.idempotency_key,
        )
        if prior is not None:
            original = SourceTask.load(prior)
            if (
                str(original.session_id) != str(session_id)
                or prior["pack_digest"] != body.approval_digest
                or original.source.source_id != body.source_id
                or original.source.version != body.version
                or original.source.digest != body.digest
                or original.budget_limit != body.budget_limit
                or digest(original.arguments) != digest(body.arguments)
            ):
                raise IdempotencyConflict(
                    "Existing source task differs from the confirmed request"
                )
            return {
                "task_id": str(prior["id"]),
                "state": prior["state"],
                "created": False,
            }
        snap = await preview(svc, owner, session_id, body)
        if snap.task_columns()["pack_digest"] != body.approval_digest:
            raise CapabilityError(
                "Source, arguments, session or price changed since confirmation"
            )
        return await _hand_over_program(repo, owner, snap, body.idempotency_key)


async def _hand_over_program(repo, owner, snap, idempotency_key):
    made = await Ledger(repo).handover(
        HandoverRequest(
            idempotency_key=idempotency_key,
            session_id=str(snap.session_id),
            profile_id=PACK_SOURCE,
            original_input=snap.approved_input(),
            budget_limit=snap.budget_limit,
            budget_currency=snap.quote["currency"],
        ),
        owner_actor_id=owner,
        snapshot=snap,
    )
    if made["created"] and not made.get("queued_behind"):
        session = await repo.get_session(str(snap.session_id), owner_actor_id=owner)
        await repo.enqueue_command(
            session_id=str(snap.session_id),
            sandbox_id=str(session["sandbox_id"]),
            kind="task.drive",
            payload={"task_id": made["task_id"]},
        )
    return made


async def active_source(svc, owner, task):
    repo = svc.repo
    snap = SourceTask.load(task)
    if snap.source.kind != "script" or snap.source.program_contract is None:
        raise CapabilityError("Source has no active program contract")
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
    source = await resolve(repo, owner, snap.source)
    if await repo.program_epoch(owner, source) != snap.program_epoch:
        raise CapabilityError("The confirmed program was suspended")
    if await pinned_image(svc, owner, owner, source) != snap.program_image:
        raise CapabilityError("Approved program environment changed")
    if digest(source.model_dump(mode="json")) != digest(
        snap.source.model_dump(mode="json")
    ):
        raise CapabilityError("Registered source metadata changed")
    return snap


async def check_script_call(svc, owner, call):
    repo = svc.repo
    task = await repo.get_task(
        str(call["task_id"]), owner_actor_id=owner, for_update=True
    )
    attempt = await repo.get_attempt(str(call["attempt_id"]), for_update=True)
    snap = await active_source(svc, owner, task)
    approved = snap.script_intent(task["pack_digest"])
    if (
        call["digest"] != digest([str(task["id"]), approved])
        or digest({key: call["detail"].get(key) for key in approved})
        != digest(approved)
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
    return snap


async def finish_script(repo, task, attempt, call):
    result = call["detail"].get("result") or {}
    outputs = None
    if call["status"] == "succeeded":
        try:
            snap = SourceTask.load(task)
            outputs = program_outputs(result, snap.source, snap.program_image)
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


async def drive_script(svc, task_id):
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
            snap = await active_source(svc, owner, task)
            if script_quote(svc) != snap.quote:
                raise CapabilityError(
                    "Script executor or quote changed before dispatch"
                )
        except (WorkbenchError, ValueError):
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
        cid = str(uuid4())
        opened = await ledger.open_attempt(
            task_id,
            human_role="not_required",
            ai_role=NO_AI,
            step_id="direct",
            step_version=snap.source.digest.removeprefix("sha256:"),
            meta={"capability_call_id": cid},
        )
        aid = opened["attempt_id"]
        await ledger.attempt_transition(aid, AttemptState.RUNNING)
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
                call_key=PACK_SOURCE + ":" + task_id,
                registration_id=str(snap.source.source_id),
                registration_digest=snap.source.digest,
                digest=digest([task_id, intent]),
                status="pending_dispatch",
                detail=intent,
            )
        )
        await reserve(repo, owner, cid, snap.quote)
    await dispatch_script(svc, owner, call)


async def dispatch_script(svc, owner, peek):
    from app.application.workbench.approved_dispatch import record_dispatch
    from app.application.workbench.commission_control import held

    repo = svc.repo
    cid = str(peek["id"])
    async with repo.transaction(independent=True):
        task = await repo.get_task(
            str(peek["task_id"]), owner_actor_id=owner, for_update=True
        )
        call = await repo.capability_call(owner, cid, lock=True)
        intent = call["detail"]
        if (
            call["status"] != "pending_dispatch"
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
    prepared = False
    try:
        async with repo.transaction():
            snap = await check_script_call(svc, owner, call)
            source = snap.source
            revision = SourceRevision.from_row(
                await repo.direct_revision(
                    owner, source.source_id, source.version, source.digest
                )
            )
            payload = program_input(revision, snap.arguments, snap.program_image)
        prepared = True
        await svc.script_executor.prepare(owner, cid, payload)
        async with repo.transaction():
            current = await repo.capability_call(owner, cid)
            await check_script_call(svc, owner, current)
        await svc.script_executor.start(owner, cid, payload)
    except Exception as exc:
        if not prepared or isinstance(exc, ScriptNotProvisioned):
            async with repo.transaction():
                await settle(
                    repo,
                    owner,
                    cid,
                    amount=Decimal(0),
                    evidence={
                        "run_id": cid,
                        "stage": getattr(exc, "stage", "before_provisioning"),
                    },
                )
                await repo.update_call(
                    owner,
                    cid,
                    "failed",
                    {
                        **intent,
                        "result": {"isError": True, "message": "Script did not start"},
                    },
                )
        else:
            from app.application.workbench.formal_script_execution import request_stop

            await request_stop(svc, owner, call)
