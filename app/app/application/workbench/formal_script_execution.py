"""Metered host dispatch. Collector reads one Job and never resubmits input."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from jsonschema.exceptions import ValidationError as JsonSchemaValidationError

from app.application.workbench import script_stops
from app.application.workbench.script_budget import settle
from app.domain.workbench.capabilities import (
    CapabilityError,
    ScriptNotProvisioned,
    digest,
)
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.formal_adapter import check_program_caller
from app.domain.workbench.formal_execution import (
    FormalTaskSnapshot,
    dependency_for_step,
    execution_steps,
    host_snapshot,
)
from app.domain.workbench.program_execution import (
    ProgramJob,
    program_input,
    program_outputs,
)
from app.domain.workbench.script_contract_generated import ProgramImage, ScriptCapture
from app.domain.workbench.script_io import (
    OutputError,
    ProgramFailure,
    program_input_receipt,
)
from app.domain.workbench.script_pricing import rated_usage
from app.domain.workbench.skill_execution import method_script_input
from app.domain.workbench.source_tasks import SourceTask


def _image(intent):
    return (
        ProgramImage.model_validate(intent["program_image"])
        if "program_image" in intent
        else None
    )


async def dispatch(svc, owner, call, intent, asset):
    repo = svc.repo
    host = intent["formal_host"]
    from app.application.workbench.approved_dispatch import DeferredBeforeSend

    try:
        await svc._initial_send(owner, call, intent)
        async with repo.transaction():
            task = await repo.get_task(host["task_id"], owner_actor_id=owner)
            snapshot = host_snapshot(task)
            from app.domain.workbench.ordinary_expert import ConsumerPlan

            draft = snapshot.draft
            bound_source = None
            leaf = None
            if snapshot.dependencies:
                from app.domain.workbench.formal_execution import execution_slot

                step = execution_steps(snapshot)[int(task["current_step"])]
                leaf = dependency_for_step(snapshot, step)
                draft = leaf.draft
                slot = execution_slot(snapshot, int(task["current_step"]))
                bound_source = (
                    snapshot.execution_source(leaf, slot)
                    if isinstance(snapshot, ConsumerPlan)
                    else snapshot.execution_source(leaf)
                )
            source = bound_source or draft.source
            source_owner = owner
            if isinstance(snapshot, ConsumerPlan) and leaf is not None:
                (
                    source_owner,
                    _,
                    source,
                ) = await svc.formal_sources.registry.leaf_source_authority(
                    owner,
                    None,
                    snapshot.reference,
                    leaf.reference,
                    source,
                    temporary=snapshot.temporary,
                )
            if source is not None and source.kind == "registered_script":
                revision = await svc.formal_sources.registry.read_direct_source(
                    source_owner, source
                )
                check_program_caller(draft, revision)
                files = []
                if isinstance(snapshot, FormalTaskSnapshot) and snapshot.originals:
                    from app.application.workbench.program_inbox import inputs
                    from app.domain.workbench.program_extraction import program_trace

                    program_trace(snapshot, intent)
                    files = await inputs(svc, owner, task["id"], snapshot.originals)
                payload = program_input(
                    revision,
                    intent["arguments"],
                    _image(intent),
                    originals=files,
                    entry_key=source.entry,
                )
            else:
                resources = await repo.skill_package_files(source_owner, asset["id"])
                payload = method_script_input(
                    asset,
                    draft,
                    intent["arguments"],
                    resources,
                    bound_source=bound_source,
                )
    except DeferredBeforeSend:
        raise
    except Exception:
        await fail_unstarted(svc, owner, call, "before_provisioning")
        return
    try:
        await svc.script_executor.prepare(owner, call["id"], payload)
        await svc._check_before_send(owner, call, intent)
        await svc.script_executor.start(owner, call["id"], payload)
    except ScriptNotProvisioned as exc:
        await fail_unstarted(svc, owner, call, exc.stage)
    except Exception as exc:
        # The reservation itself may start a billable container. Do not
        # release its budget or lose the stop request if delivery is unclear.
        if isinstance(exc, WorkbenchError):
            await script_stops.request_stop(svc, owner, call)
        elif await _missing_receipt(svc, call, stopping=True):
            await script_stops.signal_stop(svc, owner, call["id"])


async def fail_unstarted(svc, owner, call, stage):
    """Settle a proven pre-creation failure and preserve a concurrent stop atomically."""
    repo, cid = svc.repo, call["id"]
    async with repo.transaction():
        await svc._locked_call_session(owner, call)
        current = await repo.capability_call(owner, cid, lock=True)
        await settle(
            repo,
            owner,
            cid,
            amount=Decimal("0"),
            evidence={"run_id": cid, "stage": stage},
        )
        if current["status"] != "dispatching":
            return
        detail = current["detail"]
        result = {
            **script_stops.stop_marker(detail),
            "isError": True,
            "message": "Script did not start",
        }
        await svc.finish_dispatch(
            owner, current, digest(detail), {**detail, "result": result}, "failed"
        )


async def reconcile(svc):
    for call in await svc.repo.pending_metered_scripts():
        try:
            await _collect(svc, call)
        except (WorkbenchError, ValueError) as exc:
            await svc.repo.record_call_poll(
                call, "receipt_conflict:" + type(exc).__name__[:80], 3600
            )
        except Exception as exc:
            await svc.repo.record_call_poll(
                call, "collector_unavailable:" + type(exc).__name__[:80], 15
            )
        else:
            await svc.repo.record_call_poll(call)


async def _program_job(repo, call):
    intent = call["detail"]
    originals = ()
    if intent["execution_kind"] == "registry_script":
        task = await repo.get_task(
            str(call["task_id"]), owner_actor_id=call["owner_actor_id"]
        )
        snap = SourceTask.load(task)
        if not snap.matches_script_call(task, call):
            raise CapabilityError("Program receipt is outside the approved trial")
        revision = snap.source
        entry_key = snap.entry_key
        arguments = snap.arguments
        originals = snap.trial.originals if snap.trial else ()
    else:
        registered = intent.get("registered_source")
        if not registered or registered.get("kind") != "registered_script":
            return
        arguments = intent["arguments"]
        entry_key = registered["entry"]
        source_owner = intent.get("registered_source_owner")
        if intent.get("program_files"):
            from app.domain.workbench.formal_execution import snapshot_for_task
            from app.domain.workbench.formal_host import validate_host_call
            from app.domain.workbench.program_extraction import program_trace

            task = await repo.get_task(
                str(call["task_id"]), owner_actor_id=call["owner_actor_id"]
            )
            attempt = await repo.get_attempt(str(call["attempt_id"]))
            approved = validate_host_call(task, attempt, call)
            snapshot = snapshot_for_task(task)
            if not snapshot.program_excerpt:
                program_trace(snapshot, intent)
            if (
                str(source_owner) != str(call["owner_actor_id"])
                or registered != approved.model_dump(mode="json")
                or approved != snapshot.draft.source
            ):
                raise CapabilityError("Program files are outside the approved trial")
            originals = snapshot.originals
        if not source_owner:
            raise CapabilityError("Registered program owner is unavailable")
        revision = await repo.source_metadata(
            source_owner,
            registered["source"],
            int(registered["version"]),
            registered["digest"],
        )
    return ProgramJob(
        source=revision,
        arguments=arguments,
        originals=originals,
        image=_image(intent),
        entry_key=entry_key,
    )


def _failed_delivery(reason: ProgramFailure, result: dict):
    # Never return logs, partial outputs or exception text as failure evidence.
    failure = {
        "isError": True,
        "failure_kind": reason,
        "message": "Program result did not satisfy its pinned return contract",
    }
    if reason not in ("delivery", "environment"):
        # Input and environment checks both passed before the entry or output failed.
        failure["environment"] = result["environment"]
        failure["received_inputs"] = result["received_inputs"]
        code = result.get("exit_code")
        if type(code) is int:
            failure["exit_code"] = code
        try:
            capture = ScriptCapture.model_validate(result.get("capture"))
        except ValueError:
            return failure
        failure["capture"] = capture.model_dump()
    return failure


async def _collect(svc, call):
    owner, cid, intent = call["owner_actor_id"], call["id"], call["detail"]
    executor = svc.script_executor
    if intent.get("script_cleanup_pending"):
        await _release_job(svc, owner, cid)
        return
    delayed = datetime.now(UTC) - call["updated_at"] > timedelta(minutes=2)
    try:
        receipt = await executor.status(owner, cid)
    except Exception:
        if delayed:
            await _missing_receipt(svc, call)
        raise
    authorized = call["status"] == "dispatching"
    if authorized:
        try:
            await svc._check_before_send(owner, call, intent, collecting=True)
        except WorkbenchError:
            authorized = False
    if receipt["state"] in ("running", "absent"):
        if delayed or (receipt["state"] == "absent" and not authorized):
            await _missing_receipt(svc, call, stopping=receipt["state"] == "running")
        if receipt["state"] == "running" and (not authorized or delayed):
            await script_stops.request_stop(svc, owner, call, observed=True)
        return
    try:
        meter = await executor.container_meter(owner, cid)
    except Exception:
        if delayed:
            await _missing_receipt(svc, call)
        raise
    amount, evidence = rated_usage(intent["script_quote"], cid, meter)
    grants = {}
    if authorized:
        try:
            grants = await svc._dispatch_grants(owner, intent)
        except WorkbenchError:
            authorized = False
    contract_error: ProgramFailure | None = None
    job = None
    # A stopped job may still attest files it received. Never publish its outputs.
    tracks_files = intent.get("execution_kind") == "registry_script" or bool(
        intent.get("program_files")
    )
    finished = receipt.get("result") if receipt["state"] == "finished" else None
    if (authorized or tracks_files) and receipt["state"] == "finished":
        try:
            job = await _program_job(svc.repo, call)
            if job and authorized:
                received = finished or {}
                program_input_receipt(received, job.arguments, job.originals)
                program_outputs(
                    received, job.source, job.image, entry_key=job.entry_key
                )
        except OutputError as exc:
            contract_error = exc.reason
        except (WorkbenchError, ValueError, JsonSchemaValidationError):
            contract_error = "delivery"
    async with svc.repo.transaction():
        await svc._locked_call_session(owner, call)
        current = await svc.repo.capability_call(owner, cid, lock=True)
        if "consume" in await svc.repo.script_budget_entries(cid):
            return
        intent = current["detail"]
        if current["status"] == "dispatching":
            try:
                await svc._check_before_send(
                    owner, current, intent, grants=grants, collecting=True
                )
            except WorkbenchError:
                authorized = False
        await settle(svc.repo, owner, cid, amount=amount, evidence=evidence)
        if tracks_files:
            from app.application.workbench.program_inbox import settle_originals

            await settle_originals(
                svc.repo,
                owner,
                current["task_id"],
                job,
                finished if current["digest"] == call["digest"] else None,
            )
        if current["status"] == "dispatching":
            result = (
                finished
                if authorized and not script_stops.stop_marker(intent)
                else None
            )
            if result is None:
                result = {
                    **script_stops.stop_marker(intent),
                    "isError": True,
                    "failure_kind": "execution"
                    if authorized and receipt.get("error")
                    else "authority",
                    "message": receipt.get("error")
                    if authorized and receipt.get("error")
                    else "Script execution authority ended",
                }
            elif contract_error:
                result = _failed_delivery(contract_error, result)
            else:
                result = {
                    **result,
                    "isError": result["exit_code"] != 0
                    or result["timed_out"]
                    or bool(result.get("function_error")),
                }
            status = "failed" if result["isError"] else "succeeded"
            intent = {**intent, "result": result}
            await svc.repo.append_event(
                session_id=call["session_id"],
                task_id=call["task_id"],
                attempt_id=call["attempt_id"],
                kind="tool",
                event_type="capability/action_completed",
                payload={"call_id": cid, "status": status, "script_cost": str(amount)},
            )
        else:
            status = current["status"]
            await svc.repo.append_event(
                session_id=call["session_id"],
                task_id=call["task_id"],
                attempt_id=call["attempt_id"],
                kind="tool",
                event_type="capability/script_cost_settled",
                payload={"call_id": cid, "status": status, "script_cost": str(amount)},
            )
        await svc.repo.update_call(
            owner, cid, status, {**intent, "script_cleanup_pending": True}
        )
    await _release_job(svc, owner, cid)


async def _missing_receipt(svc, call, *, stopping=False) -> bool:
    """True only if this transaction newly requested a stop."""
    owner, cid = call["owner_actor_id"], call["id"]
    async with svc.repo.transaction():
        await svc._locked_call_session(owner, call)
        current = await svc.repo.capability_call(owner, cid, lock=True)
        if current["status"] != "dispatching" or current["detail"] != call["detail"]:
            return False
        await svc.repo.funding_unknown(cid)
        await svc.repo.update_call(
            owner,
            cid,
            "unknown",
            {
                **current["detail"],
                "result": {
                    **(
                        {"stop_requested": True}
                        if stopping
                        else script_stops.stop_marker(current["detail"])
                    ),
                    "isError": True,
                    "message": "Script receipt pending reconciliation",
                },
            },
        )
        await svc.repo.append_event(
            session_id=call["session_id"],
            task_id=call["task_id"],
            attempt_id=call["attempt_id"],
            kind="tool",
            event_type="capability/action_completed",
            payload={"call_id": cid, "status": "unknown"},
        )
        return stopping and not script_stops.stop_marker(current["detail"])


async def _release_job(svc, owner, cid):
    await svc.script_executor.cancel(owner, cid)
    async with svc.repo.transaction():
        current = await svc.repo.capability_call(owner, cid, lock=True)
        detail = dict(current["detail"])
        if detail.pop("script_cleanup_pending", False):
            await svc.repo.update_call(owner, cid, current["status"], detail)
