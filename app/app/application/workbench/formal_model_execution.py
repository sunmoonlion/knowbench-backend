"""One real model turn proposing one approved direct candidate invocation."""

from __future__ import annotations

import json
from decimal import Decimal

from app.application.workbench.ledger import Ledger, _turn_open
from app.application.workbench.turn import TurnResult
from app.domain.workbench.ai_roles import EXECUTOR
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.formal_execution import (
    probe_procedure,
    snapshot_for_task,
    structured_outputs,
)
from app.domain.workbench.formal_method_execution_generated import (
    FormalMethodExecutionRequest,
)
from app.domain.workbench.formal_model import PROBE_TOOL, validate_model_call
from app.domain.workbench.program_extraction import extraction_prompt
from app.domain.workbench.states import (
    ATTEMPT_TERMINAL,
    TASK_TERMINAL,
    AttemptState,
    TaskState,
)


class FormalModelExecution:
    def __init__(self, stores, driver, capabilities):
        self.stores, self.driver, self.capabilities = stores, driver, capabilities

    async def drive(self, task_id: str) -> str:
        from app.application.workbench.commission_control import (
            ScheduleChanged,
            dispatch_attempts,
        )

        async with self.stores() as repo, repo.transaction():
            task = await repo.get_task(task_id, for_update=True)
            if task["state"] in TASK_TERMINAL:
                return task["state"]
            led = Ledger(repo)
            if task.get("cancel_requested_at"):
                return (
                    await led.request_cancel(
                        task_id,
                        control="runtime",
                        owner_actor_id=str(task["owner_actor_id"]),
                    )
                )["state"]
            if (
                (task.get("original_input") or {})
                .get("client_context", {})
                .get("queued_behind")
            ):
                return task["state"]
            snapshot = snapshot_for_task(task)
            if not snapshot.uses_probe:
                raise CapabilityError("A model probe requires an explicit model test")
            probe_procedure(snapshot)
            run = await repo.test_run_for_task(task_id)
            if not run:
                raise CapabilityError("Model probe has no execution request")
            request = FormalMethodExecutionRequest.model_validate(run["request"])
            if (
                request.fingerprint() != snapshot.request_digest
                or request.execution.models != snapshot.models
            ):
                raise CapabilityError("Model probe execution request changed")
            if task["state"] == TaskState.RECEIVED:
                await led.transition(task_id, TaskState.VALIDATING)
                task = await repo.get_task(task_id)
            if task["state"] == TaskState.VALIDATING:
                await led.transition(task_id, TaskState.QUEUED)
                task = await repo.get_task(task_id)
            if task.get("active_attempt_id") or dispatch_attempts(
                await repo.list_attempts(task_id)
            ):
                # The durable claim precedes turn/start; neither timeout nor a
                # missing returned turn id permits another model request.
                return task["state"]
            if task["state"] != TaskState.QUEUED or not task.get("thread_id"):
                return task["state"]
            budget = task["budget"]
            remaining = (
                Decimal(str(budget["limit"]))
                - Decimal(str(budget["used"]))
                - Decimal(str(budget["reserved"]))
            )
            script_quote = None
            if snapshot.program_excerpt:
                tariff = self.capabilities(repo).operations.script_tariff
                if tariff is None or tariff.currency != budget["currency"]:
                    raise CapabilityError("An approved program tariff is required")
                script_quote = tariff.quote()
                # The program has its own reservation at approval. Never spend
                # that part of the case budget on the extraction turn.
                remaining -= Decimal(script_quote["maximum"])
            if remaining <= 0:
                return (
                    await led.transition(
                        task_id, TaskState.FAILED, reason={"code": "budget_limit"}
                    )
                )["state"]
            opened = await led.open_attempt(
                task_id,
                step_id="direct",
                human_role="not_required",
                ai_role=EXECUTOR,
                step_version=snapshot.definition_digest.removeprefix("sha256:"),
                reserve=remaining,
                meta={
                    "kind": "formal_method",
                    "snapshot_digest": task["pack_digest"],
                    "slot": "direct",
                    "formal_model_probe": {
                        "state": "claimed",
                        **({"script_quote": script_quote} if script_quote else {}),
                        "snapshot_digest": task["pack_digest"],
                        "tool_name": PROBE_TOOL,
                    },
                },
            )
            attempt_id = opened["attempt_id"]
            await led.attempt_transition(attempt_id, AttemptState.RUNNING)
            thread_id = task["thread_id"]
        text = (
            extraction_prompt(snapshot, PROBE_TOOL)
            if snapshot.program_excerpt
            else (
                "Call the candidate method exactly once with the supplied arguments. Await the owner's approval and report its observed result.\n"
                + json.dumps(
                    {
                        "instruction": snapshot.model_prompt,
                        "tool": PROBE_TOOL,
                        "arguments": snapshot.arguments,
                    },
                    ensure_ascii=False,
                )
            )
        )
        try:
            result = await self.driver.run_turn(
                thread_id, text, timeout=request.execution.timeout_seconds
            )
        except ScheduleChanged:
            raise
        except Exception as exc:
            result = TurnResult(
                None, None, {}, error=type(exc).__name__, platform_failure=True
            )
        return await self.finish(task_id, attempt_id, result)

    async def recover(self, task_id, *, stopped):
        async with self.stores() as repo:
            task = await repo.get_task(task_id)
            if not task.get("active_attempt_id"):
                return task["state"]
            attempt = await repo.get_attempt(str(task["active_attempt_id"]))
        return await self.finish(
            task_id,
            str(attempt["id"]),
            TurnResult(
                (attempt.get("refs") or {}).get("runtime_turn_id"),
                None,
                {},
                error="Model probe runner restarted; execution is not replayed",
                tool_stop_unconfirmed=not stopped,
            ),
            recovered=True,
            stop_confirmed=stopped,
        )

    async def finish(
        self,
        task_id: str,
        attempt_id: str,
        result: TurnResult,
        *,
        recovered: bool = False,
        stop_confirmed: bool | None = None,
    ) -> str:
        known = result.not_started or (
            result.usage_known
            and result.completion_confirmed
            and result.cost is not None
            and not result.interrupted
            and not result.timed_out
            and not result.error
            and not recovered
        )
        stopped = (
            stop_confirmed
            if stop_confirmed is not None
            else result.not_started or result.completion_confirmed
        )
        async with self.stores() as repo, repo.transaction():
            task = await repo.get_task(task_id, for_update=True)
            attempt = await repo.get_attempt(attempt_id, for_update=True)
            refs = attempt.get("refs") or {}
            original = refs.get("formal_model_probe") or {}
            if (
                str(attempt["task_id"]) != task_id
                or original.get("snapshot_digest") != task["pack_digest"]
                or original.get("tool_name") != PROBE_TOOL
                or (
                    result.turn_id
                    and refs.get("runtime_turn_id") not in (None, result.turn_id)
                )
            ):
                raise CapabilityError(
                    "The response does not belong to this model probe"
                )
            probe = {
                **original,
                "state": "finished" if known and stopped else "unknown",
                "turn_id": result.turn_id,
                "usage_known": known,
                "cost": str(result.cost) if result.cost is not None else None,
                "tokens": result.tokens,
                "not_started": result.not_started,
                "stop_confirmed": stopped,
                "error": result.error,
            }
            led = Ledger(repo)
            if attempt["status"] in ATTEMPT_TERMINAL:
                # A late stop can free the turn. It must not overwrite an earlier
                # complete observation or decide whether the bill is final.
                if not original.get("stop_confirmed"):
                    await repo.update_attempt(
                        attempt_id, refs={**refs, "formal_model_probe": probe}
                    )
                await led.turn_meter.receive(task_id, attempt_id, result)
                if stopped:
                    await led.release_turn(task_id, attempt_id=attempt_id)
                return task["state"]
            outcome, code, outputs = "failed", None, {}
            detail = (
                result.error or "Model probe did not produce one verified method result"
            )
            call_id = refs.get("capability_call_id")
            if call_id:
                call = await repo.capability_call(
                    str(task["owner_actor_id"]), call_id, lock=True
                )
                validate_model_call(task, attempt, call)
                root = await repo.call_by_key(
                    str(task["owner_actor_id"]),
                    str(task["session_id"]),
                    "task:" + task_id,
                )
                if not root or root["id"] != call["parent_call_id"]:
                    raise CapabilityError("Model result has another logical parent")
                if (
                    known
                    and stopped
                    and not result.error
                    and not result.platform_failure
                ):
                    if call["status"] == "succeeded":
                        try:
                            outputs = structured_outputs(
                                snapshot_for_task(task).draft,
                                call["detail"].get("result") or {},
                            )
                            outcome, detail = "succeeded", ""
                        except ValueError as exc:
                            detail = str(exc)
                    elif call["status"] == "expired":
                        outcome, code, detail = (
                            "failed",
                            None,
                            "Approval expired without an answer",
                        )
                    elif call["status"] == "declined":
                        outcome, code, detail = (
                            "rejected",
                            "approval_denied",
                            "Candidate operation was not approved",
                        )
                if call["status"] in ("pending_dispatch", "dispatching", "unknown"):
                    outcome = "unknown"
            if not known or not stopped:
                outcome = "unknown"
            if task["state"] == TaskState.WAITING:
                await repo.cancel_pending_interactions(
                    task_id=task_id, reason="model probe turn ended"
                )
                await led.transition(
                    task_id, TaskState.QUEUED, active_interaction_id=None
                )
                task = await repo.get_task(task_id)
            if task["state"] == TaskState.QUEUED:
                await led.transition(task_id, TaskState.RUNNING)
            if attempt["status"] == AttemptState.SUSPENDED:
                await led.attempt_transition(attempt_id, AttemptState.RUNNING)
            await repo.update_attempt(
                attempt_id,
                refs={
                    **refs,
                    "formal_model_probe": probe,
                    "formal_result": {
                        "outcome": outcome,
                        "rejection_code": code,
                        "detail": detail[:2000],
                        "outputs": outputs,
                        "outputs_digest": digest(outputs),
                    },
                },
            )
            await led.attempt_transition(
                attempt_id,
                AttemptState.COMPLETED
                if outcome == "succeeded"
                else AttemptState.FAILED,
                consumed=(result.cost or Decimal("0")) if known else Decimal("0"),
                usage_pending=not known,
                pending_cost=result.cost if not known else None,
                tokens=result.tokens,
                turn_id=result.turn_id,
                failure_code=code or (None if outcome == "succeeded" else outcome),
                retryable=False,
            )
            return (
                await led.transition(
                    task_id,
                    TaskState.SUCCEEDED if outcome == "succeeded" else TaskState.FAILED,
                    reason={"code": code or outcome, "message": detail[:500]},
                    original_input=_turn_open(task, attempt_id)
                    if not stopped
                    else None,
                )
            )["state"]
