"""Version history, expected values and cancellation for the program editor."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, get_args
from uuid import UUID

from jsonschema.exceptions import ValidationError as JsonSchemaValidationError

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench import program_inbox, script_preparation
from app.application.workbench.execution_evidence import (
    ExecutionEvidence,
    read_operation,
)
from app.application.workbench.formal_orchestration_execution import read_step_output
from app.application.workbench.ledger import Ledger
from app.application.workbench.script_usage import confirmed_charges
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import NotFound, StaleStateVersion, WorkbenchError
from app.domain.workbench.method_capabilities import TrialState
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.program_drafts import DraftTarget
from app.domain.workbench.program_execution import (
    program_outputs,
    validate_program_environment,
)
from app.domain.workbench.script_contract_generated import ScriptCapture
from app.domain.workbench.script_io import ProgramFailure, program_input_receipt
from app.domain.workbench.source_tasks import (
    SourceTask,
    TrialEnvironment,
    TrialFailure,
    TrialReceipt,
    TrialStop,
    trial_target,
)
from app.domain.workbench.states import TASK_TERMINAL, TaskState

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def evidence(
    repo: WorkbenchStore, owner: str, task: dict[str, Any], attempt: dict[str, Any]
) -> tuple[ExecutionEvidence, dict[str, Any] | None]:
    result = ExecutionEvidence(
        session_id=str(task["session_id"]), source_id=str(attempt["id"])
    )
    if (
        str(attempt["task_id"]) != str(task["id"])
        or str(attempt["session_id"]) != result.session_id
    ):
        raise NotFound("Trial attempt not found")
    result.path = "program"
    checked, _ = await read_operation(repo, owner, task, attempt, result)
    return result, checked


@dataclass(frozen=True)
class _Result:
    state: TrialState
    failure: TrialFailure | None = None
    actual: dict | None = None
    exit_code: int | None = None
    capture: ScriptCapture | None = None


def _awaiting_original(call: dict[str, Any]) -> bool:
    return call["status"] == "unknown" or (
        call["status"] == "dispatching" and bool(call.get("receipt_problem"))
    )


async def _outcome(
    repo: WorkbenchStore,
    task: dict[str, Any],
    snap: SourceTask,
    attempt: dict[str, Any] | None,
    record: ExecutionEvidence | None,
    call: dict[str, Any] | None,
) -> _Result:
    unknown = _Result("unknown", "unconfirmed")
    if record is None:
        if task["state"] == TaskState.CANCELLED:
            return _Result("stopped")
        if task["state"] in TASK_TERMINAL:
            return _Result("failed", "authority")
        return _Result("queued")
    # An automatic stop signal after a lost delivery reply proves neither
    # that the job stopped nor that the original action did not execute.
    if not attempt or not call or _awaiting_original(call):
        return unknown
    usage = record.script_usage
    if task["cancel_requested_at"] or (usage and usage.stop_requested):
        stopped = call["status"] == "not_dispatched" or (
            usage and usage.container != "pending"
        )
        return _Result("stopped" if stopped else "stopping")
    if call["status"] == "pending_dispatch":
        return _Result("queued")
    if call["status"] == "dispatching" or task["state"] not in TASK_TERMINAL:
        return _Result("running")
    result = call["detail"].get("result") or {}
    if not isinstance(result, dict):
        return unknown
    code = result.get("exit_code")
    capture = result.get("capture")
    if capture is not None:
        try:
            capture = ScriptCapture.model_validate(capture)
        except ValueError:
            return unknown
    if type(code) is not int:
        code = None
    if call["status"] != "succeeded" or task["state"] != TaskState.SUCCEEDED:
        failure = result.get("failure_kind")
        if failure != "authority" and failure not in get_args(ProgramFailure):
            failure = "timeout" if result.get("timed_out") is True else "execution"
        return _Result("failed", failure, exit_code=code, capture=capture)
    try:
        actual = program_outputs(
            result,
            snap.source,
            snap.program_image,
            archived=True,
            entry_key=snap.entry_key,
        )
        await read_step_output(
            repo,
            str(task["id"]),
            str(attempt["id"]),
            "registry-result",
            attempt.get("output_artifacts") or [],
            {"outputs": actual, "outputs_digest": digest(actual)},
        )
        # A verified output can be compared before the separate meter is available.
        if code != 0 or result.get("timed_out") is not False:
            return unknown
    except (WorkbenchError, ValueError, JsonSchemaValidationError):
        return unknown
    return _Result("succeeded", actual=actual, exit_code=code, capture=capture)


async def _scope(
    repo: WorkbenchStore,
    owner: str,
    pin: DraftTarget | ProgramTarget,
    workdraft: UUID | None,
    *,
    exact_receipt: bool = False,
) -> bool:
    if not isinstance(pin, DraftTarget):
        return False
    stored = await repo.draft_scope(owner, pin.draft_id)
    if stored == workdraft:
        return False
    # The author's usage record links to one immutable trial, including after
    # adoption. It grants no browsing, editing or control of a workshop draft.
    if workdraft is None and stored is not None and exact_receipt:
        return True
    raise NotFound("Trial not found")


async def history(
    repo: WorkbenchStore,
    owner: str,
    pin: DraftTarget | ProgramTarget,
    *,
    trial_id: UUID | None = None,
    before: UUID | None = None,
    workdraft: UUID | None = None,
) -> TrialReceipt | None:
    read_only = await _scope(
        repo,
        owner,
        pin,
        workdraft,
        exact_receipt=trial_id is not None and before is None,
    )
    tid, older = await repo.program_trial(owner, pin, trial_id=trial_id, before=before)
    if not tid:
        return None
    task = await repo.get_task(tid, owner_actor_id=owner)
    snap = SourceTask.load(task)
    scope = snap.trial
    contract = snap.source.program_contract
    if not scope or not contract or (trial_id and str(scope.trial_id) != str(trial_id)):
        raise NotFound("Trial not found")
    attempts = await repo.list_attempts(tid)
    attempt = attempts[-1] if attempts else None
    openings = (
        (await repo.list_task_events(tid, types=("attempt/opened",))) if attempt else []
    )
    events = [
        e["id"]
        for e in openings
        if attempt
        and str(e["attempt_id"]) == str(attempt["id"])
        and str(e["session_id"]) == str(snap.session_id)
    ]
    record, call = (
        await evidence(repo, owner, task, attempt) if attempt else (None, None)
    )
    result = await _outcome(repo, task, snap, attempt, record, call)
    received = None
    verified = None
    if call and call["status"] in ("succeeded", "failed"):
        receipt = call["detail"].get("result")
        if isinstance(receipt, dict) and "environment" in receipt:
            try:
                resolved = validate_program_environment(
                    receipt, snap.source, snap.program_image
                )
            except ValueError:
                result = _Result("unknown", "unconfirmed")
            else:
                verified = TrialEnvironment(
                    version=resolved.version, fingerprint=resolved.fingerprint
                )
        if isinstance(receipt, dict) and "received_inputs" in receipt:
            try:
                received = program_input_receipt(
                    receipt, snap.arguments, scope.originals
                )
            except ValueError:
                result = _Result("unknown", "unconfirmed")
    originals = await program_inbox.history(repo, owner, tid, scope.originals)
    if (
        originals
        and result.state == "succeeded"
        and (
            not received
            or any(not o.program_received_at or not o.cleared_at for o in originals)
        )
    ):
        result = _Result("unknown", "unconfirmed")
    state, actual = result.state, result.actual
    expected = scope.expected
    if expected is None:
        comparison = "none"
    elif actual is not None:
        comparison = "matched" if digest(actual) == digest(expected) else "different"
    else:
        comparison = "pending" if state in ("queued", "running") else "unavailable"
    amount = record.ledger_amount if record else None
    confirmed = False
    if amount is not None and call:
        call_id = UUID(str(call["id"]))
        charges = await confirmed_charges(repo, owner, [call_id])
        confirmed = charges.get(call_id) == Decimal(amount)
    return TrialReceipt(
        originals=originals,
        trial_id=scope.trial_id,
        task_id=task["id"],
        attempt_id=attempt["id"] if attempt else None,
        event_id=events[0] if len(events) == 1 else None,
        created_at=task["created_at"],
        state=state,
        waiting_for_capacity=state == "queued"
        and call is not None
        and script_preparation.waiting(call),
        source=trial_target(snap.source),
        entry=contract.resolve_entry(snap.entry_key).kind,
        entry_key=snap.entry_key,
        requested_python=contract.environment.version,
        verified_environment=verified,
        arguments=snap.arguments,
        expected=expected,
        actual=actual,
        comparison=comparison,
        amount=amount,
        fee_confirmed=confirmed,
        seconds=record.script_usage.seconds if record and record.script_usage else None,
        currency=snap.quote["currency"],
        payment=snap.quote["payment"],
        maximum=snap.quote["maximum"],
        failure=result.failure,
        received_inputs=received,
        capture=result.capture,
        exit_code=result.exit_code,
        can_stop=not read_only
        and state in ("queued", "running")
        and task["state"] not in TASK_TERMINAL,
        has_older=older and not read_only,
    )


async def stop(
    svc: Capabilities,
    owner: str,
    pin: DraftTarget | ProgramTarget,
    trial_id: UUID,
    body: TrialStop,
    *,
    workdraft: UUID | None = None,
) -> TrialReceipt | None:
    repo = svc.repo
    async with repo.transaction(independent=True):
        await _scope(repo, owner, pin, workdraft)
        tid, _ = await repo.program_trial(owner, pin, trial_id=trial_id)
        if not tid:
            raise NotFound("Trial not found")
        task = await repo.get_task(tid, owner_actor_id=owner, for_update=True)
        snap = SourceTask.load(task)
        if not snap.trial or snap.trial.trial_id != trial_id:
            raise NotFound("Trial not found")
        if task["state"] not in TASK_TERMINAL:
            if str(task["active_attempt_id"]) != str(body.attempt_id):
                raise StaleStateVersion(
                    "Check the current trial attempt before stopping"
                )
            if body.attempt_id and any(
                str(call["attempt_id"]) == str(body.attempt_id)
                and _awaiting_original(call)
                for call in await repo.list_task_calls(owner, tid)
            ):
                raise StaleStateVersion(
                    "Check the original trial receipt before stopping"
                )
            await Ledger(repo).request_cancel(
                tid, control="runtime", owner_actor_id=owner
            )
    return await history(repo, owner, pin, trial_id=trial_id, workdraft=workdraft)
