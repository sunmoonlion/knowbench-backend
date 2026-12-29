"""Recover delivery and usage separately for the same metered script. Never dispatch."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from jsonschema.exceptions import ValidationError as JsonSchemaValidationError

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench import (
    dispatch_authority,
    script_stops,
)
from app.application.workbench.script_budget import settle
from app.application.workbench.script_poll import poll
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.execution_receipts import (
    Delivery,
    check_target,
    execution_key,
)
from app.domain.workbench.program_execution import (
    ProgramJob,
    approved_program_image,
    program_outputs,
)
from app.domain.workbench.script_contract_generated import (
    ScriptCapture,
)
from app.domain.workbench.script_io import (
    OutputError,
    ProgramFailure,
    program_input_receipt,
)
from app.domain.workbench.script_pricing import rated_usage
from app.domain.workbench.source_tasks import SourceTask

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


def _observed(call: dict[str, Any]) -> bool:
    if call["status"] in ("succeeded", "failed"):
        return True
    # A Job found after loss of authority must never restore access to its output.
    return call["status"] == "unknown" and (call["detail"].get("result") or {}).get(
        "observed_terminal"
    ) in ("failed", "finished")


async def reconcile(svc: Capabilities) -> None:
    for call in await svc.repo.pending_metered_scripts():
        if call["detail"].get("script_cleanup_pending"):
            await poll(
                svc.repo,
                call,
                _release_job(svc, call),
                metered=True,
            )
            continue
        if not _observed(call):
            saved = await poll(svc.repo, call, _collect(svc, call), metered=True)
            if saved is None:
                continue
            call = saved
        # Use the committed call version for retry/backoff even on the first poll.
        await poll(svc.repo, call, _collect_meter(svc, call), metered=True)


async def _program_job(repo: WorkbenchStore, call: dict[str, Any]) -> ProgramJob | None:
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
        image=approved_program_image(intent),
        entry_key=entry_key,
    )


def _failed_delivery(reason: ProgramFailure, result: dict[str, Any]) -> dict[str, Any]:
    # Never return logs, partial outputs or exception text as failure evidence.
    failure: dict[str, Any] = {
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


def _delivery(
    intent: dict[str, Any],
    receipt: Delivery,
    authorized: bool,
    contract_error: ProgramFailure | None,
) -> dict[str, Any]:
    stopped = script_stops.stop_marker(intent)
    finished = receipt.state == "finished"
    raw = receipt.result if finished and authorized and not stopped else None
    if raw is None:
        error = receipt.error if authorized and not stopped else None
        result = {
            **stopped,
            "isError": True,
            "failure_kind": "execution" if error else "authority",
            "message": error or "Script execution authority ended",
        }
    elif contract_error:
        result = _failed_delivery(contract_error, raw)
    else:
        result = {
            **raw,
            "isError": raw["exit_code"] != 0
            or raw["timed_out"]
            or bool(raw.get("function_error")),
        }
    if result["isError"] and finished:
        result["observed_terminal"] = "finished"
    return result


async def _collect(svc: Capabilities, call: dict[str, Any]) -> dict[str, Any] | None:
    owner, cid, intent = call["owner_actor_id"], call["id"], call["detail"]
    executor = svc.script_executor
    if executor is None:
        raise CapabilityError("Cannot observe the original script execution")
    delayed = datetime.now(UTC) - call["updated_at"] > timedelta(minutes=2)
    try:
        check_target(executor.target, intent)
        receipt = (await executor.status(owner, cid)).for_run(
            cid, execution_key(intent)
        )
    except (OSError, WorkbenchError, ValueError):
        if delayed:
            await missing_receipt(svc, call)
        raise
    authorized = call["status"] == "dispatching"
    if authorized:
        try:
            await svc.delivery.check_before_send(owner, call, intent, collecting=True)
        except WorkbenchError:
            authorized = False
    if receipt.state in ("running", "absent"):
        if delayed or (receipt.state == "absent" and not authorized):
            await missing_receipt(svc, call, stopping=receipt.state == "running")
        if receipt.state == "running" and (not authorized or delayed):
            await script_stops.request_stop(svc, owner, call, observed=True)
        return
    if receipt.state not in ("finished", "failed"):
        raise CapabilityError("Unrecognized execution receipt")
    grants = {}
    if authorized:
        try:
            grants = await dispatch_authority.grants(svc, owner, intent)
        except WorkbenchError:
            authorized = False
    contract_error: ProgramFailure | None = None
    job = None
    # A stopped job may still attest files it received. Never publish its outputs.
    tracks_files = intent.get("execution_kind") == "registry_script" or bool(
        intent.get("program_files")
    )
    finished = receipt.result if receipt.state == "finished" else None
    if (authorized or tracks_files) and receipt.state == "finished":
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
    async with svc.repo.transaction(independent=True):
        await svc.scope.lock_call(owner, call)
        current = await svc.repo.capability_call(owner, cid, lock=True)
        if current["status"] != call["status"] or _observed(current):
            return None
        if current["status"] not in ("unknown", "dispatching"):
            return None
        if any(
            current[key] != call[key]
            for key in ("task_id", "attempt_id", "session_id", "digest")
        ):
            raise CapabilityError("Execution receipt no longer belongs to this attempt")
        if "consume" in await svc.repo.script_budget_entries(cid):
            return None
        intent = current["detail"]
        if current["status"] == "dispatching":
            try:
                await svc.delivery.check_before_send(
                    owner, current, intent, grants=grants, collecting=True
                )
            except WorkbenchError:
                authorized = False
        if tracks_files:
            from app.application.workbench.program_inbox import settle_originals

            await settle_originals(
                svc.repo,
                owner,
                current["task_id"],
                job,
                finished,
            )
        if current["status"] == "dispatching":
            result = _delivery(intent, receipt, authorized, contract_error)
            status = "failed" if result["isError"] else "succeeded"
            intent = {**intent, "result": result}
            await svc.repo.append_event(
                session_id=call["session_id"],
                task_id=call["task_id"],
                attempt_id=call["attempt_id"],
                kind="tool",
                event_type="capability/action_completed",
                payload={"call_id": cid, "status": status},
            )
        else:
            status = current["status"]
            result = dict(intent.get("result") or {})
            result["observed_terminal"] = receipt.state
            intent = {**intent, "result": result}
        await svc.repo.update_call(owner, cid, status, intent)
        return await svc.repo.capability_call(owner, cid)


async def _collect_meter(svc: Capabilities, call: dict[str, Any]) -> None:
    """The executor's terminal receipt has committed. Retry only this original meter."""
    owner, cid = call["owner_actor_id"], call["id"]
    executor = svc.script_executor
    if executor is None:
        raise CapabilityError("Cannot observe the original container meter")
    check_target(executor.target, call["detail"])
    meter = await executor.usage(owner, cid)
    intent = call["detail"]
    amount, evidence = rated_usage(intent["script_quote"], cid, meter)
    async with svc.repo.transaction(independent=True):
        await svc.scope.lock_call(owner, call)
        current = await svc.repo.capability_call(owner, cid, lock=True)
        if "consume" in await svc.repo.script_budget_entries(cid):
            # A concurrent collector committed first. Check its evidence but
            # never emit another event or request another cleanup.
            await settle(svc.repo, owner, cid, amount=amount, evidence=evidence)
            return
        if not _observed(current) or any(
            current[key] != call[key]
            for key in (
                "session_id",
                "task_id",
                "attempt_id",
                "digest",
                "status",
                "detail",
            )
        ):
            raise CapabilityError("Meter does not match the recorded execution")
        if meter.state == "not_started" and (
            current["status"] == "succeeded"
            or intent["result"].get("observed_terminal") == "finished"
            or "exit_code" in intent["result"]
        ):
            raise CapabilityError("An executed program cannot have a not-started meter")
        await settle(svc.repo, owner, cid, amount=amount, evidence=evidence)
        await svc.repo.append_event(
            session_id=current["session_id"],
            task_id=current["task_id"],
            attempt_id=current["attempt_id"],
            kind="tool",
            event_type="capability/script_cost_settled",
            payload={
                "call_id": cid,
                "status": current["status"],
                "script_cost": str(amount),
            },
        )
        await svc.repo.update_call(
            owner, cid, current["status"], {**intent, "script_cleanup_pending": True}
        )
    await _release_job(svc, call)


async def missing_receipt(
    svc: Capabilities, call: dict[str, Any], *, stopping: bool = False
) -> bool:
    """True only if this transaction newly requested a stop."""
    owner, cid = call["owner_actor_id"], call["id"]
    async with svc.repo.transaction():
        await svc.scope.lock_call(owner, call)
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


async def _release_job(svc: Capabilities, call: dict[str, Any]) -> None:
    owner, cid = call["owner_actor_id"], call["id"]
    if svc.script_executor is None:
        raise CapabilityError("Cannot release the original script execution")
    check_target(svc.script_executor.target, call["detail"])
    await svc.script_executor.cancel(owner, cid)
    async with svc.repo.transaction():
        current = await svc.repo.capability_call(owner, cid, lock=True)
        detail = dict(current["detail"])
        if detail.pop("script_cleanup_pending", False):
            await svc.repo.update_call(owner, cid, current["status"], detail)
