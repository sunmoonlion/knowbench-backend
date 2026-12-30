"""Formal verification consumes the existing test-run, task and call ledgers.

Only this runtime completion path seals evidence; no client-supplied pass result
is accepted. Cleanup may remove temporary tasks after their minimal evidence
has been retained with the admission record.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import TYPE_CHECKING, Any, cast

from app.application.workbench import formal_conditions, program_inbox
from app.application.workbench.business_approval import matches_business_request
from app.application.workbench.formal_evidence import collect_case_evidence
from app.application.workbench.formal_execution import FormalExecution
from app.application.workbench.formal_orchestration import resolve_plan
from app.application.workbench.formal_partial_delivery import (
    partial_case_delivery,
    verified_case_delivery,
)
from app.application.workbench.ledger import Ledger
from app.application.workbench.program_environment_requests import pinned_image
from app.application.workbench.session_service import SessionService
from app.application.workbench.trial_charges import trial_charges
from app.domain.workbench.capabilities import CapabilityError, require_open_protocol
from app.domain.workbench.errors import (
    Forbidden,
    IdempotencyConflict,
    NotFound,
    WorkbenchError,
)
from app.domain.workbench.formal_adapter import (
    function_evidence_adapter,
    live_registration,
)
from app.domain.workbench.formal_execution import (
    FORMAL_RUNTIME,
    FormalTaskSnapshot,
    PinnedFormalMethod,
    case_key,
    recursive_plan,
    snapshot_for_task,
    validate_values,
)
from app.domain.workbench.formal_method_admission_generated import (
    CONTRACT,
    GOVERNANCE_CHECKS,
    Check,
    FormalMethodSource,
    FormalMethodValidationReceipt,
    FormalMethodValidationResult,
    FrozenFormalMethod,
)
from app.domain.workbench.formal_method_execution_generated import (
    BranchDelivery,
    FormalExecutionCase,
    FormalExecutionCaseResult,
    FormalExecutionDecision,
    FormalMethodExecutionRequest,
    FormalMethodExecutionResult,
    PartialReport,
    PrepareBranchReview,
    ReceiveBranch,
    TrialModelPreview,
    TrialModelReview,
    evaluate_assertions,
    fingerprint,
)
from app.domain.workbench.formal_method_generated import Orchestration
from app.domain.workbench.incubation_tools import CompositionGrants
from app.domain.workbench.models import HandoverRequest
from app.domain.workbench.native_approval import approval_options
from app.domain.workbench.program_extraction import program_trace
from app.domain.workbench.script_pricing import ScriptOperation
from app.domain.workbench.states import TASK_TERMINAL, TaskState
from app.domain.workbench.tool_operations import McpOperation

if TYPE_CHECKING:
    from app.application.workbench.test_runs import KnowbotTestConductor


ACTIVE = ("accepted", "running", "waiting")


def formal_run(run):
    return (run.get("request") or {}).get("contract") == FORMAL_RUNTIME


def expanded(request):
    return [
        (case, n)
        for case in request.execution.suite.cases
        for n in range(1, case.repetitions + 1)
    ]


def initial_case(case, repetition, row=None):
    row = row or {}
    return dict(
        **({"caller": case.caller} if case.caller != "host" else {}),
        case_id=case.case_id,
        repetition=repetition,
        status="pending",
        outcome="pending",
        rejection_code=None,
        task_id=str(row["task_id"]) if row.get("task_id") else None,
        attempt_id=None,
        call_id=None,
        assertions=[],
        detail="",
    )


class FormalExecutions:
    def __init__(self, repo, capabilities, *, now=None, instruction_service=None):
        self.repo, self.capabilities = repo, capabilities
        self.instruction_service = instruction_service
        self.formal = capabilities.formal_sources
        self.now = now or (lambda: datetime.now(UTC))

    async def reviewed_policy(
        self,
        owner: str,
        request: FormalMethodExecutionRequest | FrozenFormalMethod,
        *,
        source: FormalMethodSource | None = None,
    ) -> McpOperation | ScriptOperation:
        source = source or request.draft.source
        if source is None:
            raise CapabilityError(
                "Formal execution requires a reviewed implementation source"
            )
        require_open_protocol(source.kind)
        asset = await self.formal.registry.execution_asset(owner, source)
        if source.kind == "registered_script":
            await pinned_image(self.capabilities, owner, owner, asset["program"])
        if source.kind == "service_function" and (
            self.capabilities.data_function is None
            or (
                source.entry != "read_method_input"
                and request.draft.allowed_callers != ("host",)
            )
        ):
            raise CapabilityError(
                "Function trial requires the host and configured KnowBase"
            )
        registration = live_registration(request.draft, asset)
        if (
            source.kind in ("skill_script", "registered_script")
            and self.capabilities.script_executor is None
        ):
            raise CapabilityError("Isolated script execution is unavailable")
        catalog = self.capabilities.operations
        callers = request.draft.allowed_callers
        if "model" in callers:
            model_policy = catalog.formal_policy(registration, caller="model")
            if "host" not in callers:
                return model_policy
        return catalog.formal_policy(registration)

    async def load(self, subject, run_id, caller, *, lock=False):
        owner = await self.formal._owner(subject)
        run = await self.repo.get_test_run(run_id, for_update=lock)
        if (
            not run
            or not formal_run(run)
            or run["owner_subject"] != subject
            or run["caller"] != caller
        ):
            raise NotFound("Formal execution not found")
        request = FormalMethodExecutionRequest.model_validate(run["request"])
        if run["digest"] != request.fingerprint().removeprefix("sha256:"):
            raise CapabilityError("Formal test request changed")
        return owner, run, request

    async def author(self, request: FormalMethodExecutionRequest) -> str:
        owner = await self.formal._owner(request.owner_subject)
        envs = await self.repo.list_environments(owner_actor_id=owner)
        if not any(
            str(e["id"]) == request.runner.environment_id
            and request.runner.workspace_root in (e.get("roots") or [])
            for e in envs
        ):
            raise CapabilityError(
                "The execution environment or workspace is not the author's"
            )
        return owner

    async def preview_models(
        self, body: TrialModelReview, *, caller: str
    ) -> TrialModelPreview:
        from app.application.workbench.trial_models import review_models

        if caller != "knowlab":
            raise Forbidden("Only the authoring application can review a test request")
        request = body.request
        self.formal.require_supported_graph(request.draft)
        grants = (
            await self.formal.registry.request_grants(
                request.owner_subject, request.dependencies
            )
            if request.dependencies
            else {}
        )
        async with self.repo.transaction():
            owner = await self.author(request)
            if await self.repo.get_test_run(str(request.run_id)):
                raise IdempotencyConflict(
                    "Read the submitted trial by its original run id"
                )
            dependencies = (
                await resolve_plan(
                    self.capabilities,
                    owner,
                    request.draft,
                    request.method_id,
                    grants=grants,
                )
                if isinstance(request.draft.definition.procedure, Orchestration)
                else ()
            )
            preview, _ = await review_models(
                self,
                owner,
                request,
                body.model_dump(mode="json", include={"choices"})["choices"],
                dependencies,
            )
            return preview

    async def accept(
        self, request: FormalMethodExecutionRequest, *, caller: str
    ) -> dict[str, Any]:
        self.formal.require_supported_graph(request.draft)
        run_id = str(request.run_id)
        grants = {}
        if request.dependencies:
            async with self.repo.transaction(independent=True):
                prior = await self.repo.get_test_run(run_id)
            if not prior:
                grants = await self.formal.registry.request_grants(
                    request.owner_subject, request.dependencies
                )
        async with self.repo.transaction():
            await self.repo.lock_formal_execution(run_id)
            prior = await self.repo.get_test_run(run_id, for_update=True)
            if prior:
                await self.load(request.owner_subject, run_id, caller)
                if prior["request"] != request.model_dump(mode="json", by_alias=True):
                    raise IdempotencyConflict(
                        "Execution identity was used with other content"
                    )
            else:
                owner = await self.author(request)
                for case, n in expanded(request):
                    await program_inbox.formal_selection(
                        self.capabilities,
                        owner,
                        request.execution.files_for(case.case_id, n),
                        case.input.values,
                    )
                if (
                    not isinstance(request.draft.definition.procedure, Orchestration)
                    and request.draft.definition.procedure.implementation.kind
                    not in ("skill_instruction", "registered_instruction")
                    and len(request.draft.definition.access_requirements) != 1
                ):
                    raise CapabilityError(
                        "Direct MCP execution currently requires one exact access requirement"
                    )
                if Decimal(request.execution.budget.limit) < Decimal("0.000001") * len(
                    expanded(request)
                ):
                    raise CapabilityError(
                        "Budget is too small for the number of test repetitions"
                    )
                admission = await self.formal.validate(
                    request.admission_request(), caller=caller, grants=grants
                )
                if (
                    admission["status"] != "pending"
                    or "source" in admission["missing_checks"]
                ):
                    raise CapabilityError(
                        "Execution requires a licensed source and a pending admission"
                    )
                from app.application.workbench.trial_models import check_models

                dependencies = ()
                if isinstance(request.draft.definition.procedure, Orchestration):
                    dependencies = await resolve_plan(
                        self.capabilities,
                        owner,
                        request.draft,
                        request.method_id,
                        grants=grants,
                    )
                await check_models(self, owner, request, dependencies)
                if request.draft.source and request.draft.source.is_instruction:
                    if isinstance(request.draft.definition.procedure, Orchestration):
                        raise CapabilityError(
                            "An instruction trial requires a direct tool"
                        )
                    cases = request.execution.suite.cases
                    try:
                        await self.formal.prepare_instruction_trial(
                            request.owner_subject,
                            run_id,
                            cases[0].input.values,
                            caller=caller,
                        )
                        for case in cases[1:]:
                            validate_values(
                                request.draft.definition.procedure.inputs,
                                case.input.values,
                            )
                    except ValueError as exc:
                        raise CapabilityError(
                            "Instruction case inputs do not match the declared slots"
                        ) from exc
                elif not isinstance(request.draft.definition.procedure, Orchestration):
                    await self.reviewed_policy(owner, request)
                await self.repo.insert_test_run(
                    dict(
                        run_id=run_id,
                        caller=caller,
                        owner_subject=request.owner_subject,
                        digest=request.fingerprint().removeprefix("sha256:"),
                        request=request.model_dump(mode="json", by_alias=True),
                        budget_limit=Decimal(request.execution.budget.limit),
                        timeout_seconds=request.execution.timeout_seconds,
                        max_wait_seconds=request.execution.max_wait_seconds,
                    ),
                    [
                        dict(case_id=case_key(c.case_id, n), position=i)
                        for i, (c, n) in enumerate(expanded(request))
                    ],
                )
        return await self.status(request.owner_subject, run_id, caller=caller)

    async def status(self, subject: str, run_id: str, *, caller: str) -> dict[str, Any]:
        owner, run, request = await self.load(subject, run_id, caller)
        admission = await self.formal.validation(subject, run_id, caller=caller)
        rows = {r["case_id"]: r for r in await self.repo.list_test_cases(run_id)}
        cases, actions = [], []
        for case, n in expanded(request):
            row = rows[case_key(case.case_id, n)]
            result: dict = row.get("result") or initial_case(case, n, row)
            pending = not row.get("result")
            # Refresh only outstanding file evidence, never the sealed trial decision.
            outstanding = any(
                not f["program_received_at"] for f in result.get("program_files", [])
            )
            task = None
            if row.get("task_id") and (pending or outstanding):
                task = await self.repo.get_task(
                    str(row["task_id"]), owner_actor_id=owner
                )
                if request.execution.files_for(case.case_id, n):
                    files = await program_inbox.formal_receipts(
                        self.repo, task, request, case.case_id, n
                    )
                    result = {**result, "program_files": files}
            if task and pending:
                try:
                    choices = formal_conditions.frontier(task)["conditions"]
                except CapabilityError:
                    cases.append({**result, "detail": "原条件记录不全，请核对原回执。"})
                    continue
                if choices:
                    result = {
                        **result,
                        "conditions": formal_conditions.summary(choices),
                    }
                attempts = await self.repo.list_attempts(str(task["id"]))
                result = {
                    **result,
                    "status": "waiting"
                    if task["state"] == TaskState.WAITING
                    else "running",
                }
                if attempts:
                    attempt = attempts[-1]
                    result["attempt_id"] = str(attempt["id"])
                    call_id = (attempt.get("refs") or {}).get("capability_call_id")
                    result["call_id"] = call_id
                    if call_id and run["status"] in ACTIVE:
                        call = await self.repo.capability_call(owner, call_id)
                        if call["status"] == "awaiting_approval" and call.get(
                            "interaction_id"
                        ):
                            if (
                                request.draft.source
                                and request.draft.source.kind == "registered_script"
                            ):
                                result["program_trace"] = program_trace(
                                    snapshot_for_task(task), call["detail"]
                                ).model_dump(mode="json")
                            interaction = await self.repo.get_interaction(
                                str(call["interaction_id"]), owner_actor_id=owner
                            )
                            token = call["detail"].get("approval_token")
                            if result.get("program_files"):
                                try:
                                    await program_inbox.check_formal_assignment(
                                        self.capabilities,
                                        owner,
                                        task["id"],
                                        snapshot_for_task(task),
                                        call["detail"]["arguments"],
                                        preview=True,
                                    )
                                except WorkbenchError:
                                    token = None
                                    result["detail"] = (
                                        "原件、权限或工作区已变化，请停止本轮并回原问题核对。"
                                    )
                            decisions = [
                                o["value"]
                                for o in approval_options(interaction)
                                if o.get("value") in ("accept", "decline")
                            ]
                            if (
                                token
                                and decisions
                                and matches_business_request(interaction, call, token)
                                and str(call["task_id"]) == str(task["id"])
                                and str(call["attempt_id"]) == str(attempt["id"])
                                and str(interaction["id"])
                                == str(task.get("active_interaction_id"))
                                and interaction["target_state_version"]
                                == task["state_version"]
                                and interaction["status"] == "pending"
                                and interaction["expires_at"] > self.now()
                                and task["state"] not in TASK_TERMINAL
                            ):
                                prompt = interaction["prompt"]
                                actions.append(
                                    dict(
                                        call_id=call_id,
                                        case_id=case.case_id,
                                        repetition=n,
                                        interaction_id=str(interaction["id"]),
                                        token=token,
                                        approval_kind="business",
                                        decisions=decisions,
                                        target_state_version=interaction[
                                            "target_state_version"
                                        ],
                                        subject_digest=call["digest"],
                                        expires_at=interaction["expires_at"],
                                        title=prompt["title"],
                                        question=prompt["question"],
                                        subject=prompt.get("subject") or {},
                                    )
                                )
            if row.get("branch_report"):
                field = (
                    "verified_steps" if result["outcome"] == "succeeded" else "partial"
                )
                result = {**result, field: row["branch_report"]}
            cases.append(result)
        state = {"accepted": "pending", "error": "failed", "timeout": "failed"}.get(
            run["status"], run["status"]
        )
        if state in ("pending", "running", "waiting") and (
            actions or run.get("blocked_reason")
        ):
            state = "waiting"
        spent = await self.repo.test_run_spent(run_id)
        charges = await trial_charges(
            self.repo, owner, request, state, admission, cases, spent
        )
        return FormalMethodExecutionResult.model_validate(
            dict(
                contract=FORMAL_RUNTIME,
                run_id=run_id,
                request_id=request.request_id,
                method_id=request.method_id,
                request_digest=request.fingerprint(),
                models=request.execution.models,
                suite=request.execution.suite.reference(),
                status=state,
                admission=admission,
                cases=cases,
                program_charges=charges,
                spent=str(spent),
                currency=request.execution.budget.currency,
                actions=actions,
            )
        ).model_dump(mode="json", by_alias=True)

    async def receive_branch(
        self, subject, run_id, command, *, caller, received_only=False
    ):
        async with self.repo.transaction():
            owner, run, request = await self.load(subject, run_id, caller, lock=True)
            if command.request_id != request.request_id or run["status"] in ACTIVE:
                raise Forbidden("Branch delivery requires the original finished trial")
            key = case_key(command.case_id, command.repetition)
            saved = await self.repo.test_branch_delivery(run_id, key, command.step)
            if not saved or not saved["report"]:
                raise NotFound("This case has no partial delivery")
            report = PartialReport.model_validate(saved["report"])
            expected = fingerprint(
                [
                    request.fingerprint(),
                    saved["task_id"],
                    command.case_id,
                    command.repetition,
                    report.model_dump(
                        mode="json", exclude={"scope_digest", "received"}
                    ),
                ]
            )
            if (
                expected != report.scope_digest
                or command.scope_digest != report.scope_digest
            ):
                raise IdempotencyConflict("The reviewed branch scope changed")
            step = next((s for s in report.steps if s.step == command.step), None)
            if (
                not step
                or step.state != "accepted"
                or not step.artifact
                or not step.artifact.output_names
            ):
                raise Forbidden("Only verified branch outputs may be received")
            outputs = saved["outputs"]
            if outputs is None and saved["outcome"] == "succeeded":
                outputs = await self.repo.sealed_step_outputs(
                    owner, run_id, command.case_id, command.repetition, command.step
                )
            if outputs is None:
                raise Forbidden("Verified artifact content is unavailable")
            preparing = isinstance(command, PrepareBranchReview)
            if (preparing or received_only) and not saved["received_at"]:
                raise Forbidden(
                    "Receive the verified branch before preparing its review"
                )
            if preparing and command.artifact != step.artifact:
                raise IdempotencyConflict("The selected artifact version changed")
            stamp = (
                datetime.fromisoformat(saved["received_at"])
                if saved["received_at"]
                else self.now()
            )
            try:
                delivery = BranchDelivery(
                    **command.model_dump(include=set(ReceiveBranch.model_fields)),
                    review=saved["review"],
                    run_id=request.run_id,
                    method_id=request.method_id,
                    artifact=step.artifact,
                    received_at=stamp,
                    outputs=outputs,
                )
            except ValueError as exc:
                raise IdempotencyConflict(
                    "The retained artifact no longer matches its receipt"
                ) from exc
            if isinstance(command, PrepareBranchReview):
                try:
                    review = delivery.prepare_review(command.criteria)
                except ValueError as exc:
                    raise CapabilityError("Invalid review output selection") from exc
                if delivery.review != review:
                    previous = delivery.review.digest if delivery.review else None
                    if command.previous != previous:
                        raise IdempotencyConflict(
                            "Review draft changed. Reopen the branch"
                        )
                    await self.repo.save_branch_review(
                        run_id, key, command.step, review.model_dump(mode="json")
                    )
                    delivery = delivery.model_copy(update={"review": review})
            if not saved["received_at"]:
                await self.repo.receive_test_branch(
                    run_id, key, command.step, stamp.isoformat()
                )
            return delivery.model_dump(mode="json")

    async def decide(
        self,
        subject: str,
        run_id: str,
        call_id: str,
        body: FormalExecutionDecision,
        *,
        caller: str,
    ) -> dict[str, Any]:
        owner, run, request = await self.load(subject, run_id, caller)
        if body.owner_subject != subject or run["status"] not in ACTIVE:
            raise Forbidden("This execution cannot accept an action decision")
        row = next(
            (
                r
                for r in await self.repo.list_test_cases(run_id)
                if r["case_id"] == case_key(body.case_id, body.repetition)
            ),
            None,
        )
        call = await self.repo.capability_call(owner, call_id)
        if (
            not row
            or not row.get("task_id")
            or str(call.get("task_id")) != str(row["task_id"])
            or not (
                call["detail"].get("formal_host") or call["detail"].get("formal_probe")
            )
        ):
            raise Forbidden("Action does not belong to this execution case")
        from pydantic import ValidationError

        from app.domain.workbench.capabilities import ActionDecision

        try:
            answer = ActionDecision(
                token=body.token,
                decision=body.decision,
                subject_digest=body.subject_digest,
                interaction_id=body.interaction_id,
                target_state_version=body.target_state_version,
            )
        except ValidationError as exc:
            raise Forbidden("Invalid action decision") from exc
        await self.capabilities.actions.decide(owner, call_id, answer)
        return await self.status(subject, run_id, caller=caller)

    async def cancel(self, subject, run_id, *, caller):
        async with self.repo.transaction():
            await self.repo.lock_formal_execution(run_id)
            owner, run, request = await self.load(subject, run_id, caller, lock=True)
            if run["status"] in ACTIVE:
                for row in await self.repo.list_test_cases(run_id):
                    if row.get("task_id"):
                        await Ledger(self.repo).request_cancel(
                            str(row["task_id"]), control="runtime", owner_actor_id=owner
                        )
                await self.finish(
                    run,
                    request,
                    forced="cancelled",
                    detail="Cancelled by the author; dispatched external effects are not rolled back",
                )
        return await self.status(subject, run_id, caller=caller)

    async def record_case(
        self,
        run: dict[str, Any],
        request: FormalMethodExecutionRequest,
        case: FormalExecutionCase,
        n: int,
        row: dict[str, Any],
    ) -> None:
        task = await self.repo.get_task(str(row["task_id"]), for_update=True)
        snapshot = None
        if task["state"] in (TaskState.CANCELLED, TaskState.FAILED):
            from app.application.workbench.formal_recursive_runtime import (
                settle_ancestors,
            )

            try:
                snapshot = snapshot_for_task(task)
            except (ValueError, TypeError):
                # Invalid snapshots remain unqualified evidence; do not infer a
                # call tree or fabricate closure facts from a corrupt definition.
                snapshot = None
            if snapshot is not None and recursive_plan(snapshot):
                await settle_ancestors(
                    self.repo,
                    task,
                    snapshot,
                    outcome="cancelled"
                    if task["state"] == TaskState.CANCELLED
                    else "failed",
                    detail="Root task terminated before the complete tree returned",
                )
        attempts = await self.repo.list_attempts(str(task["id"]))
        attempt = attempts[-1] if attempts else None
        refs = (attempt or {}).get("refs") or {}
        actual: dict[str, Any] = refs.get("formal_result") or {}
        if not actual and refs.get("capability_call_id"):
            call = await self.repo.capability_call(
                str(task["owner_actor_id"]), refs["capability_call_id"]
            )
            if call["status"] in ("dispatching", "unknown", "succeeded"):
                actual = {
                    "outcome": "unknown",
                    "detail": "Execution stopped before the external result was settled; consult the retained call. External effects are not rolled back.",
                }
        outcome = actual.get("outcome") or (
            "cancelled" if task["state"] == TaskState.CANCELLED else "failed"
        )
        if (
            isinstance(request.draft.definition.procedure, Orchestration)
            and outcome == "succeeded"
        ):
            exports = refs.get("formal_exports")
            if task["state"] != TaskState.SUCCEEDED or not exports:
                rejection = task.get("rejection") or {}
                outcome = "failed"
                actual = {
                    "rejection_code": rejection.get("code"),
                    "detail": rejection.get("message")
                    or "The expert did not complete its declared exports",
                }
            else:
                actual = {**actual, **exports}
        assertions = (
            evaluate_assertions(case, actual.get("outputs") or {})
            if outcome == "succeeded"
            else ()
        )
        passed = outcome == case.expected.outcome and (
            all(a.passed for a in assertions)
            if outcome == "succeeded"
            else actual.get("rejection_code") == case.expected.rejection_code
        )
        result = {
            **initial_case(case, n, row),
            "status": "passed"
            if passed
            else "cancelled"
            if outcome == "cancelled"
            else "failed",
            "outcome": outcome,
            "rejection_code": actual.get("rejection_code"),
            "attempt_id": str(attempt["id"]) if attempt else None,
            "call_id": refs.get("capability_call_id"),
            "assertions": [a.model_dump(mode="json") for a in assertions],
            "detail": actual.get("detail")
            or (task.get("rejection") or {}).get("message")
            or "",
        }
        program = (
            request.draft.source and request.draft.source.kind == "registered_script"
        )
        if (case.uses_probe or program) and refs.get("capability_call_id"):
            call = await self.repo.capability_call(
                str(task["owner_actor_id"]), refs["capability_call_id"]
            )
            if program:
                try:
                    trace = program_trace(snapshot_for_task(task), call["detail"])
                    result["program_trace"] = trace.model_dump(mode="json")
                except ValueError:
                    result.update(
                        status="failed",
                        outcome="failed",
                        detail="程序参数或取值依据与批准的试跑不符",
                    )
            invocation = call["detail"].get("invocation") or {}
            if (
                case.uses_probe
                and (not program or result.get("program_trace"))
                and all(invocation.get(k) for k in ("thread_id", "turn_id", "call_id"))
                and call.get("parent_call_id")
            ):
                result["model_trace"] = {
                    "thread_id": invocation["thread_id"],
                    "turn_id": invocation["turn_id"],
                    "tool_call_id": invocation["call_id"],
                    "method_call_id": str(call["parent_call_id"]),
                }
        if request.execution.files_for(case.case_id, n):
            # Settlement clears on receipt. Also clear assignments cancelled or
            # rejected before dispatch without inferring a delivery.
            await self.repo.release_trial_originals(
                str(task["owner_actor_id"]), task["id"], []
            )
            try:
                files = await program_inbox.formal_receipts(
                    self.repo, task, request, case.case_id, n
                )
                result["program_files"] = files
                if outcome == "succeeded" and any(
                    not f["program_received_at"] or not f["cleared_at"] for f in files
                ):
                    raise ValueError("Missing program receipt")
            except (ValueError, NotFound):
                result.update(
                    status="failed",
                    outcome="failed",
                    detail="程序原件交接或清退记录待核",
                    assertions=[],
                )
                actual = {}
        try:
            if choices := formal_conditions.frontier(task)["conditions"]:
                result["conditions"] = formal_conditions.summary(choices)
        except CapabilityError:
            result.update(
                status="failed",
                outcome="failed",
                detail="原条件记录不全，请核对原回执。",
                assertions=[],
            )
            actual = {}
        result = FormalExecutionCaseResult.model_validate(result).model_dump(
            mode="json"
        )
        await self.repo.update_test_case(
            str(run["run_id"]),
            row["case_id"],
            result=result,
            outputs=actual.get("outputs") or {},
            partial_delivery=await partial_case_delivery(
                self.repo, request, task, snapshot, case, n, result, attempts
            ),
        )

    async def finish(
        self,
        run: dict[str, Any],
        request: FormalMethodExecutionRequest,
        *,
        forced: str | None = None,
        detail: str = "",
        grants: CompositionGrants | None = None,
    ) -> None:
        """Caller serializes this run. Retained evidence is sealed only once."""
        run_id, owner = (
            str(run["run_id"]),
            await self.formal._owner(request.owner_subject),
        )
        rows = {r["case_id"]: r for r in await self.repo.list_test_cases(run_id)}
        # Case assertions may already have a result. The sealed evidence also
        # requires the final debit, even for zero-rated jobs. Never wait to cancel.
        if not forced and await self.repo.test_run_awaits_script_meter(run_id):
            if run.get("blocked_reason") != "script_meter_pending":
                await self.repo.update_test_run(
                    run_id, blocked_reason="script_meter_pending"
                )
            return
        results, evidence_cases = [], []
        for case, n in expanded(request):
            row = rows[case_key(case.case_id, n)]
            if not row.get("result"):
                if row.get("task_id"):
                    task = await self.repo.get_task(str(row["task_id"]))
                    if forced and task["state"] not in TASK_TERMINAL:
                        await Ledger(self.repo).request_cancel(
                            str(task["id"]), control="runtime", owner_actor_id=owner
                        )
                    await self.record_case(run, request, case, n, row)
                    row = next(
                        r
                        for r in await self.repo.list_test_cases(run_id)
                        if r["case_id"] == row["case_id"]
                    )
                else:
                    result = {
                        **initial_case(case, n),
                        "status": "cancelled" if forced == "cancelled" else "failed",
                        "outcome": "cancelled" if forced == "cancelled" else "failed",
                        "detail": detail,
                    }
                    await self.repo.update_test_case(
                        run_id, row["case_id"], result=result
                    )
                    row["result"] = result
            result = row["result"]
            results.append(result)
            evidence_cases.append(
                await collect_case_evidence(self.repo, request, case, n, result)
            )
        thresholds = all(
            sum(r["status"] == "passed" for r in results if r["case_id"] == c.case_id)
            >= c.minimum_passes
            for c in request.execution.suite.cases
        )
        known = all(
            r["outcome"] not in ("pending", "unknown", "cancelled") for r in results
        )
        governed = all(e["validated"] for e in evidence_cases)
        leaves = ()
        instruction = bool(request.draft.source and request.draft.source.is_instruction)
        try:
            licensed = await self.formal._source(
                owner, request.owner_subject, request.draft.source
            )
            if isinstance(request.draft.definition.procedure, Orchestration):
                bindings = []
                leaves = await resolve_plan(
                    self.capabilities,
                    owner,
                    request.draft,
                    request.method_id,
                    bindings=bindings,
                    grants=grants,
                )
                policies = {}
                inference_refs = set()
                for leaf in leaves:
                    if leaf.draft.source is None:
                        continue
                    if leaf.draft.source.is_instruction:
                        inference_refs.add(
                            fingerprint(leaf.reference.model_dump(mode="json"))
                        )
                        continue
                    policy = await self.reviewed_policy(
                        owner,
                        leaf,
                        source=next(
                            (
                                b.source
                                for b in bindings
                                if b.reference == leaf.reference
                            ),
                            None,
                        ),
                    )
                    policies[fingerprint(leaf.reference.model_dump(mode="json"))] = (
                        policy.policy_digest
                    )
                licensed = licensed and all(
                    isinstance(step.get("governance"), dict)
                    and isinstance(step["governance"].get("operation"), dict)
                    and (
                        bool(step["governance"].get("instruction"))
                        if fingerprint(step.get("reference")) in inference_refs
                        else fingerprint(step.get("reference")) in policies
                        and step["governance"]["operation"].get("policy_digest")
                        == policies[fingerprint(step.get("reference"))]
                    )
                    for evidence_case in evidence_cases
                    for step in evidence_case.get("steps", [])
                )
            elif not instruction:
                policy = await self.reviewed_policy(owner, request)
                licensed = licensed and all(
                    not e["governance"]
                    or e["governance"]["operation"]["policy_digest"]
                    == policy.policy_digest
                    for e in evidence_cases
                )
        except WorkbenchError:
            licensed = False
        if any(
            leaf.draft.source and leaf.draft.source.is_instruction for leaf in leaves
        ):
            from app.application.workbench.formal_method_catalog import (
                instruction_receipt_cost,
            )

            by_ref = {
                fingerprint(leaf.reference.model_dump(mode="json")): leaf
                for leaf in leaves
            }
            metered_ids = set()
            try:
                for evidence_case in evidence_cases:
                    for step in evidence_case.get("steps", []):
                        dep = by_ref.get(fingerprint(step.get("reference")))
                        if dep and dep.draft.source and dep.draft.source.is_instruction:
                            instruction_receipt_cost(
                                step["governance"]["instruction"],
                                dep.draft.source,
                                evidence_case["snapshot_digest"],
                                step["model_turn_ids"],
                                request.execution.budget.currency,
                                metered_ids,
                            )
            except (WorkbenchError, ValueError, KeyError, TypeError):
                governed = False
        covered = formal_conditions.coverage(
            request.draft.definition.procedure, evidence_cases
        )
        if not covered and not detail and known and thresholds and governed:
            detail = "仍有条件未分别验证成立和不成立两条路径，请补充独立样例。"
        passed = (
            covered
            and not forced
            and thresholds
            and known
            and governed
            and licensed
            and all(
                any(
                    r["status"] == "passed"
                    and r["outcome"] == "succeeded"
                    and r.get("caller", "host") == caller
                    for r in results
                )
                for caller in request.draft.allowed_callers
            )
        )
        state = (
            "passed" if passed else "cancelled" if forced == "cancelled" else "failed"
        )
        from app.application.workbench.script_budget import task_script_cost

        script_cases = (
            any(
                leaf.draft.source
                and leaf.draft.source.kind in ("skill_script", "registered_script")
                for leaf in leaves
            )
            if isinstance(request.draft.definition.procedure, Orchestration)
            else bool(
                request.draft.source
                and request.draft.source.kind in ("skill_script", "registered_script")
            )
        )
        script_total = Decimal(0)
        for row in rows.values():
            if row.get("task_id"):
                script_total += await task_script_cost(self.repo, row["task_id"])
        script_cases = script_cases or bool(script_total)
        evidence = dict(
            contract=FORMAL_RUNTIME,
            request_digest=request.fingerprint(),
            suite=request.execution.suite.reference().model_dump(mode="json"),
            definition_digest=request.draft.definition.digest(),
            adapter="knowbench/formal-instruction-host/v1"
            if instruction
            else "knowbench/formal-orchestration-tree-host/v1"
            if any(
                e.get("adapter") == "knowbench/formal-orchestration-tree-host/v1"
                for e in evidence_cases
            )
            else "knowbench/formal-orchestration-host/v1"
            if isinstance(request.draft.definition.procedure, Orchestration)
            else function_evidence_adapter(request.draft)
            if request.draft.source and request.draft.source.kind == "service_function"
            else "knowbench/formal-a2a-host/v1"
            if request.draft.source and request.draft.source.kind == "a2a"
            else "knowbench/formal-mcp-caller-probe/v1"
            if "model" in request.draft.allowed_callers
            else "knowbench/formal-script-host/v1"
            if script_cases
            else "knowbench/formal-mcp-host/v1",
            cases=evidence_cases,
            model_cost=str(await self.repo.test_run_spent(run_id) - script_total),
            **({"script_cost": str(script_total)} if script_cases else {}),
            external_provider_billing=(
                "metered_model_request"
                if instruction
                or any(
                    leaf.draft.source and leaf.draft.source.is_instruction
                    for leaf in leaves
                )
                else "metered_scripts_and_model"
                if request.execution.model_probe and script_cases
                else "metered_scripts"
                if script_cases
                else "reviewed_no_incremental_fee"
            )
            if licensed
            else "unverified",
            sealed_at=self.now().isoformat(),
        )
        if "model" in request.draft.allowed_callers:
            evidence["validated_callers"] = (
                sorted(request.draft.allowed_callers) if passed else []
            )
        missing_promises = request.uncovered_promises(
            {
                r["case_id"]
                for r in results
                if r["status"] == "passed" and r["outcome"] == "succeeded"
            }
        )
        review = (
            self.formal.business_review(
                request.owner_subject,
                request.method_id,
                request.draft,
                request.execution.suite.digest,
            )
            if passed
            and not missing_promises
            and all(r["status"] == "passed" for r in results)
            else None
        )
        if review is not None:
            evidence["business_review_digest"] = review.fingerprint
        receipt = None
        if passed:
            receipt = FormalMethodValidationReceipt.model_validate(
                {
                    **request.admission_request().model_dump(
                        mode="json", by_alias=True, exclude={"draft"}
                    ),
                    "definition_digest": request.draft.definition.digest(),
                    "source_digest": request.draft.source.fingerprint()
                    if request.draft.source
                    else None,
                    "checks": sorted(
                        GOVERNANCE_CHECKS | ({"business"} if review else set())
                    ),
                    "uncovered": []
                    if review
                    else [
                        {
                            "scenario": request.draft.definition.capability_declaration.promises[
                                promise
                            ],
                            "reason": f"Missing passing assertions for delivery promise {promise}",
                            "scope": "Private use within the tested scope",
                        }
                        for promise in sorted(missing_promises)
                    ]
                    if missing_promises
                    else [
                        {
                            "scenario": "Real-service business effectiveness beyond the supplied assertions",
                            "reason": "This run checks typed outputs and governance, not every natural-language business rule or supplier scenario",
                            "scope": (
                                "Private use of the tested single-turn instruction and its metered model route"
                                if instruction
                                else "Private use within the tested definition, sources and approved container tariffs"
                                if script_cases
                                else "Private use within the tested definition and source; only adapters reviewed as having no incremental provider fees are admitted"
                            ),
                        }
                    ],
                    "completed_at": self.now(),
                    "execution": dict(
                        **(
                            {"validated_callers": sorted(request.draft.allowed_callers)}
                            if "model" in request.draft.allowed_callers
                            else {}
                        ),
                        contract=FORMAL_RUNTIME,
                        request_digest=request.fingerprint(),
                        suite_id=request.execution.suite.suite_id,
                        suite_version=request.execution.suite.version,
                        suite_digest=request.execution.suite.digest,
                        evidence_digest=fingerprint(evidence),
                    ),
                }
            )
        admission = FormalMethodValidationResult(
            contract=CONTRACT,
            run_id=request.run_id,
            status=state,
            receipt=receipt,
            missing_checks=()
            if passed
            else tuple(
                cast(Check, check)
                for check in sorted(GOVERNANCE_CHECKS - {"definition", "dependencies"})
            ),
            details=(
                "Test results and the declared validation scope are recorded in the receipt"
                if passed
                else detail
                or (
                    "Execution did not satisfy its test thresholds and required governance evidence; "
                    + "; ".join(
                        f"{e['result']['case_id']}:{','.join(e['errors'])}"
                        for e in evidence_cases
                        if e["errors"]
                    )
                )[:2000],
            ),
        )
        if passed:
            for observed in evidence_cases:
                delivery = verified_case_delivery(request, observed)
                if delivery is not None:
                    case_result = observed["result"]
                    await self.repo.update_test_case(
                        run_id,
                        case_key(case_result["case_id"], case_result["repetition"]),
                        partial_delivery=delivery,
                    )
        await self.repo.seal_formal_execution(
            owner, run_id, admission.model_dump(mode="json"), evidence
        )
        await self.repo.update_test_run(
            run_id,
            status=state,
            blocked_reason=None,
            finished_at=self.now(),
            cleanup_after=self.now() + timedelta(days=7),
        )
        await self.repo.reconcile_test_run_spent(run_id)


async def advance_formal(conductor: KnowbotTestConductor, run_id: str) -> None:
    """Called by the existing conductor, using its account and queue lifecycle."""
    factory = conductor.formal_capabilities
    if factory is None:
        return
    task_id = None
    async with conductor.stores() as reader:
        async with reader.transaction():
            initial = await reader.get_test_run(run_id)
            if not initial or initial["status"] not in ACTIVE:
                return
            planning = FormalMethodExecutionRequest.model_validate(initial["request"])
            closed = bool(planning.draft.source and planning.draft.source.kind == "a2a")
            rows = await reader.list_test_cases(run_id)
            upcoming = next((row for row in rows if not row.get("result")), None)
            needs_plan = not upcoming or not upcoming.get("task_id")
            deadline = (
                planning.execution.timeout_seconds + planning.execution.max_wait_seconds
            )
            expired = (
                conductor.now() - initial["created_at"]
            ).total_seconds() > deadline
            if (
                initial.get("blocked_reason") == "script_meter_pending"
                and not expired
                and await reader.test_run_awaits_script_meter(run_id)
            ):
                return
        grants = {}
        if needs_plan and not expired and not closed:
            grants = await factory(reader).formal_sources.registry.request_grants(
                planning.owner_subject, planning.dependencies
            )
    async with conductor.stores() as repo, repo.transaction():
        await repo.lock_formal_execution(run_id)
        run = await repo.get_test_run(run_id, for_update=True)
        if not run or run["status"] not in ACTIVE:
            return
        svc = FormalExecutions(repo, factory(repo), now=conductor.now)
        request = FormalMethodExecutionRequest.model_validate(run["request"])
        if request != planning:
            raise IdempotencyConflict("Execution request changed during authorization")
        # A pre-closure trial may already have an outstanding remote action.
        # Keep that record available for verification and never create a new attempt.
        if closed:
            if run.get("blocked_reason") != "external_delegation_closed":
                await repo.update_test_run(
                    run_id, blocked_reason="external_delegation_closed"
                )
            return
        now = conductor.now()
        if (
            (now - run["created_at"]).total_seconds()
            > request.execution.timeout_seconds + request.execution.max_wait_seconds
        ):
            await svc.finish(
                run,
                request,
                forced="failed",
                detail="Execution and waiting deadline exceeded",
            )
            return
        rows = await repo.list_test_cases(run_id)
        current = next((r for r in rows if not r.get("result")), None)
        if not needs_plan and (not current or not current.get("task_id")):
            # Another worker advanced the case between the two reads. The next
            # tick qualifies that case before it is started or sealed.
            return
        task = None
        if current and current.get("task_id"):
            task_id = str(current["task_id"])
            task = await repo.get_task(task_id)
            waiting = task["state"] == TaskState.WAITING or bool(
                (task.get("original_input") or {})
                .get("client_context", {})
                .get("queued_behind")
            )
            attempts = await repo.list_attempts(task_id)
            # Queue and approval waits are disjoint ledger intervals. Rebuild
            # both from their timestamps, independent of polling and restarts.
            queue_events = await repo.list_task_events(
                task_id, types=("task/queued", "task/dequeued")
            )
            queued_at = None
            total_wait = timedelta()
            for event in queue_events:
                if event["type"] == "task/queued" and queued_at is None:
                    queued_at = event["created_at"]
                elif event["type"] == "task/dequeued" and queued_at is not None:
                    total_wait += max(
                        timedelta(), min(now, event["created_at"]) - queued_at
                    )
                    queued_at = None
            if queued_at is not None:
                until = (
                    min(now, task["updated_at"])
                    if task["state"] in TASK_TERMINAL
                    else now
                )
                total_wait += max(timedelta(), until - queued_at)
            seen_calls = set()
            for prior in attempts:
                prior_call = (prior.get("refs") or {}).get("capability_call_id")
                if not prior_call or prior_call in seen_calls:
                    continue
                seen_calls.add(prior_call)
                observed = await repo.capability_call(
                    str(task["owner_actor_id"]), prior_call
                )
                if observed.get("interaction_id"):
                    interaction = await repo.get_interaction(
                        str(observed["interaction_id"])
                    )
                    until = min(now, interaction["consumed_at"] or now)
                    total_wait += max(timedelta(), until - interaction["created_at"])
            elapsed_wait = max(
                int(current["waited_seconds"] or 0), int(total_wait.total_seconds())
            )
            if (
                not queue_events
                and not seen_calls
                and waiting
                and current["waiting_since"] is not None
            ):
                elapsed_wait += max(
                    0, int((now - current["waiting_since"]).total_seconds())
                )
            delta = elapsed_wait - int(current["waited_seconds"] or 0)
            await repo.update_test_run(
                run_id, waited_seconds=run["waited_seconds"] + delta
            )
            await repo.update_test_case(
                run_id,
                current["case_id"],
                waited_seconds=elapsed_wait,
                waiting_since=now if waiting else None,
            )
            run = await repo.get_test_run(run_id)
            if not run or run["status"] not in ACTIVE:
                return
        waited = int(run["waited_seconds"] or 0)
        expired = (
            waited > request.execution.max_wait_seconds
            or (
                run["started_at"] is None
                and (now - run["created_at"]).total_seconds()
                > request.execution.max_wait_seconds
            )
            or (
                run["started_at"] is not None
                and (now - run["started_at"]).total_seconds() - waited
                > request.execution.timeout_seconds
            )
        )
        if expired:
            await svc.finish(
                run,
                request,
                forced="failed",
                detail="Execution or approval waiting deadline exceeded",
            )
            return
        if current is None:
            await svc.finish(run, request, grants=grants)
            return
        case, repetition = expanded(request)[current["position"]]
        if task and task["state"] in TASK_TERMINAL:
            current = next(
                r
                for r in await repo.list_test_cases(run_id)
                if r["case_id"] == current["case_id"]
            )
            await svc.record_case(run, request, case, repetition, current)
            return
        try:
            account = await conductor._account(repo, "formal-tests/" + run_id, request)
        except WorkbenchError as exc:
            await svc.finish(run, request, forced="failed", detail=str(exc)[:1000])
            return
        blocked = None
        if not account.online:
            blocked = "computer_offline"
        elif await repo.current_sandbox(account.actor_id) is None:
            blocked = "sandbox_unavailable"
        if blocked:
            if run.get("blocked_reason") != blocked:
                await repo.update_test_run(run_id, blocked_reason=blocked)
            return
        if run["started_at"] is None:
            await repo.update_test_run(
                run_id, status="running", started_at=now, blocked_reason=None
            )
        elif run.get("blocked_reason"):
            await repo.update_test_run(run_id, blocked_reason=None)
        if current.get("task_id"):
            task_id = str(current["task_id"])
        else:
            dependencies = ()
            bindings = []
            if isinstance(request.draft.definition.procedure, Orchestration):
                try:
                    dependencies = await resolve_plan(
                        factory(repo),
                        account.actor_id,
                        request.draft,
                        request.method_id,
                        values=case.input.values,
                        bindings=bindings,
                        grants=grants,
                    )
                except WorkbenchError as exc:
                    await svc.finish(
                        run, request, forced="failed", detail=str(exc)[:1000]
                    )
                    return
            try:
                pins = await program_inbox.formal_selection(
                    svc.capabilities,
                    account.actor_id,
                    request.execution.files_for(case.case_id, repetition),
                    case.input.values,
                )
            except WorkbenchError as exc:
                await svc.finish(run, request, forced="failed", detail=str(exc)[:1000])
                return
            session = await SessionService(repo).start(
                owner_actor_id=account.actor_id,
                kind="expert",
                project_id=account.project_id,
                title=f"方法验证 {case.case_id} · {repetition}",
                origin="knowlab-test",
            )
            snapshot = FormalTaskSnapshot(
                runtime_contract=FORMAL_RUNTIME,
                originals=pins,
                run_id=request.run_id,
                case_id=case.case_id,
                repetition=repetition,
                request_digest=request.fingerprint(),
                method_id=request.method_id,
                draft=request.draft,
                arguments=case.input.values,
                dependencies=dependencies,
                bindings=tuple(bindings),
                definition_digest=request.draft.definition.digest(),
                caller=case.caller,
                program_excerpt=case.input.program_excerpt,
                model_prompt=case.input.model_prompt,
                models=request.execution.models
                if case.uses_probe or request.execution.model_probe is None
                else None,
                model_probe=request.execution.model_probe if case.uses_probe else None,
            )
            per_case = (Decimal(request.execution.budget.limit) / len(rows)).quantize(
                Decimal("0.000001"), rounding=ROUND_DOWN
            )
            if per_case <= 0:
                raise CapabilityError(
                    "Budget is too small for the number of test repetitions"
                )
            made = await Ledger(repo).handover(
                HandoverRequest(
                    idempotency_key=f"formal-{run_id}-{current['position']}",
                    session_id=session["session_id"],
                    profile_id=f"formal-test:{request.run_id}",
                    original_input=case.execution_input(),
                    budget_limit=per_case,
                    budget_currency=request.execution.budget.currency,
                    client_context={
                        "entry": "formal-method-execution",
                        "run_id": run_id,
                    },
                ),
                owner_actor_id=account.actor_id,
                snapshot=PinnedFormalMethod(snapshot, str(request.revision)),
            )
            task_id = made["task_id"]
            await program_inbox.assign(repo, account.actor_id, task_id, pins)
            await repo.update_test_case(
                run_id,
                current["case_id"],
                task_id=task_id,
                session_id=session["session_id"],
                project_id=account.project_id,
            )
            if (
                case.uses_probe
                or (request.draft.source and request.draft.source.is_instruction)
            ) and not made.get("queued_behind"):
                talk = await repo.get_session(session["session_id"])
                await repo.enqueue_command(
                    session_id=session["session_id"],
                    sandbox_id=str(talk["sandbox_id"]),
                    kind="task.drive",
                    payload={"task_id": task_id},
                )
    if task_id and not case.uses_probe:
        await FormalExecution(conductor.stores, factory).drive(task_id)
