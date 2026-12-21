"""账房：Task/Attempt 唯一的状态转换入口、预算账、Interaction 的签发与原子消费。

每个方法都在一个事务里把「状态 + 事件 + 关联账」一起提交（I4、I12、F-LEDGER-01）。
调用方（网页接口、编排、扫描器）不得绕开它直接改表。
"""

from __future__ import annotations

import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench import collaboration_runtime, commission_control
from app.application.workbench.catalog import (
    SNAPSHOT_SOURCES,
    PinnedTestCatalog,
    pack_for_task,
    retired_fixed_task,
)
from app.application.workbench.turn import TurnResult
from app.domain.workbench.ai_roles import ExecutionDuty
from app.domain.workbench.bounded_turn import BoundedTurn
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import (
    ConversationChangeRefused,
    DataChoiceInvalid,
    EnvironmentOffline,
    IdempotencyConflict,
    InteractionRejected,
    KnowbotInvalid,
    NoSuchExpert,
    ProjectDirectoryMissing,
    ProjectRequired,
    RootOutsideWhitelist,
    StaleStateVersion,
    WheelHeldByOther,
)
from app.domain.workbench.expert_lookup import LegacyMatchRetired, legacy_match
from app.domain.workbench.formal_execution import (
    DIRECT_TASK_SOURCES,
    PinnedFormalMethod,
    is_formal,
    is_formal_host,
    is_formal_model,
    uses_host_driver,
)
from app.domain.workbench.knowbots import is_knowbot
from app.domain.workbench.method_catalog import CapabilityMethodCatalog
from app.domain.workbench.method_plan import AnyMethodPlan
from app.domain.workbench.models import Budget, HandoverRequest, InteractionPrompt
from app.domain.workbench.ordinary_expert import ConsumerPlan
from app.domain.workbench.packs import current_pack_version
from app.domain.workbench.projects import (
    link_online,
    matches_project_directory,
    workspace_allowed,
)
from app.domain.workbench.scheduling import ProjectLane, lane_of
from app.domain.workbench.source_tasks import (
    PROGRAM_TASKS,
    PROGRAM_TRIAL,
    PROGRAM_TURN,
    SourceTask,
)
from app.domain.workbench.states import (
    ATTEMPT_TERMINAL,
    PLATFORM_FAILURE,
    TASK_TERMINAL,
    AttemptRole,
    AttemptState,
    TaskState,
    WaitingReason,
    Wheel,
    validate_attempt_transition,
    validate_task_transition,
    wheel_after_task_state,
)
from app.domain.workbench.step_view import reason_text
from app.domain.workbench.task_requirements import TaskRequirements, from_manual
from app.domain.workbench.tokens import token_hash

INTERACTION_TTL = timedelta(hours=72)


def _same_turn_waits(task: dict[str, Any], waits: list[dict[str, Any]]) -> bool:
    """Only independent requests of the running native turn share its revision."""
    attempt = task.get("active_attempt_id")
    if not attempt or not waits or task.get("cancel_requested_at"):
        return False
    request_ids = {(row["request_id"], row.get("capability_call_id")) for row in waits}
    if any(bool(native) == bool(action) for native, action in request_ids):
        return False
    if any(action for _, action in request_ids):
        # A method action may coexist with a native ask only in the same live turn.
        if (
            sum(bool(action) for _, action in request_ids) != 1
            or not all(
                row.get("thread_id")
                and row.get("turn_id")
                and row["kind"] == "tool_approval"
                for row in waits
            )
            or len({(row["thread_id"], row["turn_id"]) for row in waits}) != 1
        ):
            return False
    return (
        task["state"] == TaskState.WAITING
        and task["waiting_reason"] in (WaitingReason.APPROVAL, WaitingReason.INPUT)
        and len(request_ids) == len(waits)
        and all(
            row["kind"] in ("tool_approval", "question")
            and row["attempt_id"] == attempt
            and row["session_id"] == task["session_id"]
            and row["target_state_version"] == task["state_version"]
            for row in waits
        )
    )


def _budget(row: dict[str, Any]) -> Budget:
    b = row["budget"]
    return Budget(
        currency=b.get("currency", "CNY"),
        limit=None if b.get("limit") is None else Decimal(str(b["limit"])),
        reserved=Decimal(str(b.get("reserved", "0"))),
        used=Decimal(str(b.get("used", "0"))),
    )


def _unresolved_usage(
    attempt: dict[str, Any], observed: TurnResult | None = None
) -> dict[str, Any]:
    refs = attempt.get("refs") or {}
    probe = refs.get("formal_model_probe") or {}
    if observed is not None:
        if observed.not_started:
            return {}
        if refs.get("runtime_turn_id") and observed.turn_id != refs["runtime_turn_id"]:
            raise IdempotencyConflict("Observation belongs to another model turn")
        if observed.usage_final and observed.cost is not None:
            return {
                "consumed": observed.cost,
                "turn_id": observed.turn_id,
                "tokens": observed.tokens,
            }
        return {
            "usage_pending": True,
            "turn_id": observed.turn_id,
            "tokens": observed.tokens,
            "pending_cost": observed.cost,
        }
    if (
        not refs.get("runtime_turn_id")
        and "native_dispatch_revision" not in refs
        and not refs.get("permission_revocation")
        and not (probe and not probe.get("not_started"))
    ):
        return {}
    reported = (refs.get("usage_observed") or {}).get("estimated_cost")
    return {
        "usage_pending": True,
        "turn_id": refs.get("runtime_turn_id"),
        "pending_cost": Decimal(str(reported)) if reported is not None else None,
    }


def writes_files(task: dict[str, Any]) -> bool:
    """这件委托的专家会不会往项目里写成稿文件（0015 §3.3）。认不出专家包时按会写算，照旧指向底稿。"""
    if is_formal(task) or task.get("pack_source") in DIRECT_TASK_SOURCES:
        return False
    if task.get("pack_source") in SNAPSHOT_SOURCES:
        # Dynamic catalogs select the actual deliverables during execution.
        return True
    try:
        pack = pack_for_task(task)
    except ValueError:
        # Cancellation must not depend on a newer/unknown pack's view parser.
        return True
    return pack is None or bool(pack.deliverable_files())


def _turn_open(task: dict[str, Any], attempt_id: Any) -> dict[str, Any]:
    """委托的原始输入上记一笔：Codex 里那一轮还没确认停下，项目先占着（0034 §三.1）。"""
    original = dict(task["original_input"])
    context = dict(original.get("client_context") or {})
    context["turn_open"] = {
        "attempt_id": str(attempt_id) if attempt_id else None,
        "since": datetime.now(UTC).isoformat(),
    }
    original["client_context"] = context
    return original


class Ledger:
    def __init__(self, repo: WorkbenchStore):
        self.repo = repo

    async def open_method_step(
        self, task_id: str, *, expected_version: int, planning_turn: int | None = None
    ) -> dict[str, Any]:
        from app.application.workbench.execution_plan import open_method_step

        return await open_method_step(
            self,
            task_id,
            expected_version=expected_version,
            planning_turn=planning_turn,
        )

    async def open_method_plan(
        self, task_id: str, *, expected_version: int
    ) -> dict[str, Any]:
        from app.application.workbench.method_plans import open_plan

        return await open_plan(self, task_id, expected_version=expected_version)

    async def accept_method_plan(
        self,
        task_id: str,
        *,
        attempt_id: str,
        expected_version: int,
        proposal: AnyMethodPlan,
    ) -> dict[str, Any]:
        from app.application.workbench.method_plans import accept_plan

        return await accept_plan(
            self,
            task_id,
            attempt_id=attempt_id,
            expected_version=expected_version,
            proposal=proposal,
        )

    # ---------------- 建单 = 交出方向盘 ----------------
    async def handover(
        self,
        req: HandoverRequest,
        *,
        owner_actor_id: str,
        tenant: str = "default",
        profile_version: str | None = None,
        expert_pack_version: str | None = None,
        snapshot: PinnedTestCatalog
        | ConsumerPlan
        | PinnedFormalMethod
        | SourceTask
        | BoundedTurn
        | None = None,
        pins: list[dict[str, Any]] | None = None,
        resolution: dict[str, Any] | None = None,
        task_requirements: TaskRequirements | None = None,
        continuation_of: str | None = None,
        revision_of: str | None = None,
    ) -> dict[str, Any]:
        """F-INTAKE-01/02、F-ADMIT-01、F-WHEEL-01：幂等建单、首事件、wheel=runtime，同一提交。

        调用方在交接前核定版本、试跑或正式来源，资料和授权证据随任务一同提交。
        """
        collaboration_runtime.reject_identity(req.client_context)
        collaboration_runtime.reject_identity(req.original_input)
        if legacy_match(req.profile_id, req.profile_version or profile_version):
            raise LegacyMatchRetired()
        digest = req.digest()
        async with self.repo.transaction():
            prior = await self.repo.find_task_by_idempotency(
                tenant=tenant,
                owner_actor_id=owner_actor_id,
                profile_id=req.profile_id,
                idempotency_key=req.idempotency_key,
            )
            if prior is not None:
                if isinstance(
                    snapshot,
                    (
                        PinnedFormalMethod,
                        SourceTask,
                        BoundedTurn,
                        ConsumerPlan,
                        PinnedTestCatalog,
                    ),
                ) and (
                    prior.get("pack_digest") != snapshot.task_columns()["pack_digest"]
                    or prior.get("pack_source")
                    != snapshot.task_columns()["pack_source"]
                ):
                    raise IdempotencyConflict("Task snapshot changed")
                prior_input = prior.get("original_input") or {}
                author_request = (
                    prior.get("pack_source") == "knowlab-test"
                    and prior_input.get("task_requirements_origin") == "author_request"
                    and task_requirements is None
                )
                if prior["request_digest"] != digest or (
                    not author_request
                    and prior_input.get("task_requirements")
                    != (
                        task_requirements.model_dump(mode="json")
                        if task_requirements
                        else None
                    )
                ):
                    raise IdempotencyConflict(
                        "same idempotency key with a different request",
                        task_id=str(prior["id"]),
                    )
                return {
                    "task_id": str(prior["id"]),
                    "state": prior["state"],
                    "created": False,
                }
            embedded = isinstance(snapshot, SourceTask) and snapshot.turn is not None
            if req.profile_id in PROGRAM_TASKS or isinstance(snapshot, SourceTask):
                if (
                    not isinstance(snapshot, SourceTask)
                    or req.profile_id != snapshot.origin
                    or snapshot.origin not in (PROGRAM_TRIAL, PROGRAM_TURN)
                    or not (snapshot.turn or snapshot.trial)
                    or (
                        snapshot.turn is not None
                        and (
                            snapshot.trial is not None
                            or req.idempotency_key != str(snapshot.turn.call_id)
                            or snapshot.turn.invocation.get("session_id")
                            != req.session_id
                        )
                    )
                    or (
                        snapshot.trial is not None
                        and req.idempotency_key != str(snapshot.trial.trial_id)
                    )
                    or snapshot.source.kind != "script"
                    or snapshot.source.program_contract is None
                    or str(snapshot.owner) != owner_actor_id
                    or str(snapshot.session_id) != req.session_id
                    or snapshot.budget_limit != req.budget_limit
                    or snapshot.quote["currency"] != req.budget_currency
                    or snapshot.approved_input() != req.original_input
                ):
                    raise CapabilityError(
                        "Expected the approved program and its original session"
                    )
            if is_knowbot(req.profile_id):
                raise NoSuchExpert("no such expert", profile_id=req.profile_id)
            session = await self.repo.get_session(
                req.session_id, owner_actor_id=owner_actor_id, for_update=True
            )
            bounded = isinstance(snapshot, (BoundedTurn, SourceTask))
            if isinstance(snapshot, SourceTask) and (
                (
                    snapshot.trial is not None
                    and (
                        session.get("origin") != PROGRAM_TRIAL
                        or str(session["sandbox_id"]) != str(snapshot.trial.sandbox)
                    )
                )
                or (
                    snapshot.turn is not None
                    and (
                        session.get("origin") not in (None, "direct_answer")
                        or str(session["sandbox_id"]) != str(snapshot.turn.sandbox)
                        or session["kind"] != snapshot.turn.scene
                        or session["thread_id"]
                        != snapshot.turn.invocation.get("thread_id")
                    )
                )
                or snapshot.budget_limit != Decimal(snapshot.quote["maximum"])
                or req.client_context
                or req.attachments
                or pins
                or resolution
                or continuation_of
                or revision_of
                or task_requirements
            ):
                raise ConversationChangeRefused(
                    "Program execution authority does not match"
                )
            if isinstance(snapshot, BoundedTurn) and (
                session.get("origin") != snapshot.origin
                or str(snapshot.owner) != owner_actor_id
                or str(snapshot.sandbox) != str(session["sandbox_id"])
                or req.profile_id != snapshot.origin
                or req.idempotency_key != str(snapshot.request_id)
                or req.budget_limit != Decimal(snapshot.quote["maximum"])
                or req.budget_currency != snapshot.quote["currency"]
                or pins
                or resolution
                or continuation_of
                or task_requirements
                or req.attachments
                or req.client_context
            ):
                raise ConversationChangeRefused("Bounded turn authority does not match")
            if (
                not embedded and session["kind"] != ("chat" if bounded else "expert")
            ) or session["archived_at"] is not None:
                raise ConversationChangeRefused(
                    "start an independent expert conversation"
                )
            if session["wheel"] != Wheel.user or session["active_task_id"] is not None:
                raise WheelHeldByOther(
                    "the task runtime already holds the wheel of this session",
                    session_id=req.session_id,
                )
            queued_behind = None
            if not bounded:
                if session["project_id"] is None:
                    raise ProjectRequired(
                        "put this conversation into a project before asking the expert",
                        session_id=req.session_id,
                    )
                if session["environment_id"] is None:
                    raise ProjectDirectoryMissing("choose a working directory first")
                # 项目内分析串行；只读目录查找用独立队列，同队列后到者等待。
                project = await self.repo.get_project(
                    str(session["project_id"]),
                    owner_actor_id=owner_actor_id,
                    for_update=True,
                )
                if project.get("archived_at") or not matches_project_directory(
                    session, project
                ):
                    raise ConversationChangeRefused(
                        "restore and verify the original expert project"
                    )
                environment = await self.repo.get_environment(
                    str(session["environment_id"]),
                    owner_actor_id=owner_actor_id,
                    for_update=True,
                )
                if not link_online(environment):
                    raise EnvironmentOffline(
                        "the machine of this project is offline; the expert works on it",
                        environment_id=str(session["environment_id"]),
                    )
                if not workspace_allowed(environment, project["workspace_root"]):
                    raise RootOutsideWhitelist("verify the original workspace")
                busy = await self.repo.active_task_of_project(
                    str(session["project_id"]), lane=lane_of(req.profile_id)
                )
                queued_behind = str(busy["id"]) if busy is not None else None
            author_request = False
            if isinstance(snapshot, PinnedTestCatalog) and isinstance(
                snapshot.pack, CapabilityMethodCatalog
            ):
                question = str(req.original_input.get("text") or "")
                if task_requirements is None:
                    task_requirements = from_manual(
                        question=question,
                        expert_digest=snapshot.digest,
                        capabilities=tuple(
                            c.id for c in snapshot.pack.public_capabilities
                        ),
                    )
                    author_request = True
                task_requirements.verify(
                    question=question, expert_digest=snapshot.digest
                )
            elif task_requirements is not None:
                raise DataChoiceInvalid(
                    "capability requirements need a capability expert"
                )
            if snapshot is None and pins:
                raise DataChoiceInvalid("this expert takes no data")
            task_id = str(uuid.uuid4())
            budget = Budget(currency=req.budget_currency, limit=req.budget_limit)
            client_context = dict(req.client_context)
            if queued_behind:
                client_context["queued_behind"] = queued_behind
            task = {
                "id": task_id,
                "session_id": req.session_id,
                "owner_actor_id": owner_actor_id,
                "tenant": tenant,
                "idempotency_key": req.idempotency_key,
                "request_digest": digest,
                "profile_id": req.profile_id,
                "profile_version": snapshot.version
                if isinstance(
                    snapshot,
                    (PinnedFormalMethod, SourceTask, BoundedTurn, ConsumerPlan),
                )
                else snapshot.pack.version
                if snapshot
                else (
                    req.profile_version
                    or profile_version
                    or current_pack_version(req.profile_id)
                ),
                **(snapshot.task_columns() if snapshot else {}),
                "expert_pack_version": expert_pack_version,
                "original_input": {
                    "input": req.original_input,
                    "attachments": req.attachments,
                    "client_context": client_context,
                    **(
                        {"task_requirements_origin": "author_request"}
                        if author_request
                        else {}
                    ),
                    **(
                        {"task_requirements": task_requirements.model_dump(mode="json")}
                        if task_requirements
                        else {}
                    ),
                },
                "thread_id": None if embedded else session["thread_id"],
                "environment_id": None if bounded else str(session["environment_id"]),
                "project_root": None if bounded else session["project_root"],
                "project_id": None if bounded else str(session["project_id"]),
                "state": TaskState.RECEIVED,
                "budget": budget.as_json(),
            }
            assignment = await collaboration_runtime.runtime.admit_task(
                self.repo,
                task,
                continuation_of=continuation_of,
                target=session["agent_target"],
            )
            await self.repo.insert_task(
                task,
                budget_parent=continuation_of or revision_of,
                confirmed=isinstance(snapshot, ConsumerPlan),
            )
            if pins:
                await self.repo.pin_task_data(task_id, pins)
            if resolution is not None:
                await self.repo.insert_task_resolution(
                    {**resolution, "task_id": task_id}
                )
            await self.repo.append_event(
                session_id=req.session_id,
                kind="task",
                event_type="task/received",
                payload={
                    "human_role": "per_step",
                    "ai_role": "per_step",
                    "agent_dispatch": assignment.record(),
                    "task_id": task_id,
                    "profile_id": req.profile_id,
                    "budget": budget.as_json(),
                    "queued_behind": queued_behind,
                },
                task_id=task_id,
            )
            # A tool called inside the live user turn only needs its own budget
            # and receipt. It must never take control of the conversation.
            if queued_behind is None and not embedded:
                await self._give_wheel(session, task_id)
            elif queued_behind is not None:
                await self.repo.append_event(
                    session_id=req.session_id,
                    kind="task",
                    event_type="task/queued",
                    payload={"task_id": task_id, "behind": queued_behind},
                    task_id=task_id,
                )
            if req.budget_limit is not None and not (continuation_of or revision_of):
                await self.repo.ledger_append(
                    task_id=task_id,
                    attempt_id=None,
                    entry="topup",
                    amount=req.budget_limit,
                    note="initial budget",
                    actor_id=owner_actor_id,
                )
            return {
                "task_id": task_id,
                "state": TaskState.RECEIVED,
                "created": True,
                "queued_behind": queued_behind,
            }

    async def _give_wheel(self, session: dict[str, Any], task_id: str) -> None:
        """方向盘交给任务运行时：对话记下在跑的 Task，事件留痕。调用方持有事务与行锁。"""
        await self.repo.cas_session_wheel(
            str(session["id"]),
            expected_version=int(session["state_version"]),
            wheel=Wheel.runtime,
            active_task_id=task_id,
        )
        await self.repo.append_event(
            session_id=str(session["id"]),
            kind="wheel",
            event_type="wheel/handover",
            payload={"from": "user", "to": "runtime", "task_id": task_id},
            task_id=task_id,
        )

    async def start_next_queued(self, project_id: str) -> str | None:
        """对账用：项目里没有活跃委托却有排队的，放行最早的一件（0034 §三.2）。"""
        async with self.repo.transaction():
            first = None
            lanes: tuple[ProjectLane, ...] = ("execution", "lookup")
            for lane in lanes:
                started = await self._start_next_queued(project_id, lane=lane)
                first = first or started
            return first

    async def hold_unpriced_turn(
        self, task: dict[str, Any], attempt_id: str, result: TurnResult
    ) -> str:
        """An observed call without a price must not close for zero or trigger rework."""
        if str(task.get("active_attempt_id")) != attempt_id or result.not_started:
            raise IdempotencyConflict("Missing original dispatch for unpriced usage")
        tid = str(task["id"])
        code = "model_cost_unverified"
        await self.attempt_transition(
            attempt_id,
            AttemptState.FAILED,
            tokens=result.tokens,
            turn_id=result.turn_id,
            failure_code=code,
            usage_pending=True,
            retryable=False,
        )
        return (
            await self.transition(
                tid,
                TaskState.FAILED,
                reason={"code": code, "cost": "unknown", "platform": True},
                original_input=None
                if result.completion_confirmed
                else _turn_open(task, attempt_id),
            )
        )["state"]

    async def hold_file_retry(
        self, task: dict[str, Any], attempt_id: str, result: TurnResult
    ) -> str:
        """Settle the blocked attempt before acceptance, planning or automatic rework."""
        if (
            str(task.get("active_attempt_id")) != attempt_id
            or not result.file_retry_blocked
        ):
            raise IdempotencyConflict("File review requires the active attempt")
        task_id = str(task["id"])
        attempt = await self.repo.get_attempt(attempt_id)
        code = "file_retry_requires_review"
        known = result.usage_final and result.cost is not None
        await self.attempt_transition(
            attempt_id,
            AttemptState.FAILED,
            consumed=result.cost if known and result.cost is not None else Decimal("0"),
            usage_pending=not known,
            pending_cost=None if known else result.cost,
            tokens=result.tokens,
            turn_id=result.turn_id,
            failure_code=code,
            retryable=False,
        )
        if not result.completion_confirmed:
            return (
                await self.transition(
                    task_id,
                    TaskState.FAILED,
                    reason={"platform": True, "code": "file_retry_stop_unconfirmed"},
                    original_input=_turn_open(task, attempt_id),
                )
            )["state"]
        note = "已阻止放宽限制后重新写入。请核对本轮文件变更和当前版本。原写入结果不明时，请勿重做。"
        await self.repo.append_event(
            session_id=str(task["session_id"]),
            kind="task",
            event_type="step/stopped",
            payload={
                "step_id": attempt["step_id"],
                "note": note,
                "by": "policy",
                "reason": code,
            },
            task_id=task_id,
            attempt_id=attempt_id,
        )
        await self.open_interaction(
            task_id,
            kind="input",
            waiting_reason=WaitingReason.INPUT,
            attempt_id=attempt_id,
            prompt=InteractionPrompt(
                title="请核对文件后再决定是否重做",
                question=note,
                options=[
                    {"id": "stop", "label": "停止"},
                    {"id": "reviewed_rework", "label": "已核对，重做这一步"},
                ],
                subject={"step_id": attempt["step_id"], "block_code": code},
            ),
        )
        return TaskState.WAITING

    async def settle_unattended(
        self,
        task_id: str,
        *,
        expected_version: int,
        reason: dict,
        stopped: bool,
        observed: TurnResult | None = None,
    ) -> str | None:
        """没人推的委托收尾（0034 §三.2）：记着取消的收成「已取消」，否则「失败」（平台）；开着的尝试一起关。

        不重开这一步：Codex 那一轮可能还在跑，重开就是双跑。那一轮花了多少拿不到了，原因里记「费用待核对」。
        `stopped`：那一轮确认停下了才放行下一位；没确认就先占着项目（`turn_open`），最多 TURN_HOLD_SECONDS。
        读到之后有人动过（版本变了）就不动，返回 None。
        """
        async with self.repo.transaction():
            # All task/attempt writers lock the task first. A cancellation or
            # new dispatch cannot change the active attempt between these reads.
            task = await self.repo.get_task(task_id, for_update=True)
            if uses_host_driver(task):
                # Formal actions recover from their durable common-call receipt,
                # never a model watchdog's stopped/unknown-turn inference.
                return None
            attempt = (
                await self.repo.get_attempt(
                    str(task["active_attempt_id"]), for_update=True
                )
                if task.get("active_attempt_id") is not None
                else None
            )
            if (
                int(task["state_version"]) != expected_version
                or TaskState(task["state"]) in TASK_TERMINAL
            ):
                return None
            cancelled = task.get("cancel_requested_at") is not None
            if attempt is not None and attempt["status"] not in ATTEMPT_TERMINAL:
                if cancelled:
                    target = AttemptState.CANCELLED
                elif attempt["status"] == AttemptState.SUSPENDED:
                    target = AttemptState.ABANDONED
                else:
                    target = AttemptState.FAILED
                await self.attempt_transition(
                    str(attempt["id"]),
                    target,
                    failure_code="cancelled" if cancelled else PLATFORM_FAILURE,
                    retryable=False,
                    **_unresolved_usage(attempt, observed),
                )
            done = await self.transition(
                task_id,
                TaskState.CANCELLED if cancelled else TaskState.FAILED,
                reason=(
                    {"by": "user", "cost": "unknown"}
                    if cancelled
                    else {**reason, "cost": "unknown", "platform": True}
                ),
                original_input=(
                    None if stopped else _turn_open(task, task.get("active_attempt_id"))
                ),
            )
            return done["state"]

    async def _start_next_queued(
        self, project_id: str, *, lane: ProjectLane
    ) -> str | None:
        """前一位专家到终态：排在后面的下一位开始（0017 专家团：一次一位）。调用方持有事务。

        锁住项目、确认没有委托占着（同提交时的判法，含 Codex 里那一轮还没确认停下的），再选下一位、交接、
        排命令：取消一件排着的委托不会把再后面的一件放进来和在跑的同跑（0034 评审）。
        """
        await self.repo.get_project(project_id, for_update=True)
        if await self.repo.active_task_of_project(project_id, lane=lane) is not None:
            return None
        while nxt := await self.repo.next_queued_task(project_id, lane=lane):
            if not legacy_match(nxt["profile_id"], nxt.get("profile_version")):
                break
            await self.transition(
                str(nxt["id"]),
                TaskState.CANCELLED,
                reason={"by": "platform", "code": LegacyMatchRetired.code},
                advance_queue=False,
            )
        else:
            return None
        session = await self.repo.get_session(str(nxt["session_id"]), for_update=True)
        if session["wheel"] != Wheel.user or session["active_task_id"] is not None:
            return None  # 这段对话正忙着别的：等下一次终态再看
        task_id = str(nxt["id"])
        original = dict(nxt["original_input"])
        context = dict(original.get("client_context") or {})
        context.pop("queued_behind", None)
        original["client_context"] = context
        await self.repo.cas_task(
            task_id,
            expected_version=int(nxt["state_version"]),
            original_input=original,
            thread_id=session.get("thread_id"),
        )
        await self._give_wheel(session, task_id)
        await self.repo.append_event(
            session_id=str(session["id"]),
            kind="task",
            event_type="task/dequeued",
            payload={"task_id": task_id},
            task_id=task_id,
        )
        await self.repo.enqueue_command(
            session_id=str(session["id"]),
            sandbox_id=str(session["sandbox_id"]),
            kind="task.drive",
            payload={"task_id": task_id},
        )
        return task_id

    # ---------------- 状态转换（唯一入口） ----------------
    async def transition(
        self,
        task_id: str,
        target: TaskState | str,
        *,
        expected_version: int | None = None,
        waiting_reason: WaitingReason | str | None = None,
        reason: dict | None = None,
        actor_id: str | None = None,
        original_input: dict[str, Any] | None = None,
        advance_queue: bool = True,
        **extra_fields: Any,
    ) -> dict[str, Any]:
        target = TaskState(target)
        async with self.repo.transaction():
            task = await self.repo.get_task(task_id, for_update=True)
            if target not in TASK_TERMINAL and legacy_match(
                task["profile_id"], task.get("profile_version")
            ):
                raise LegacyMatchRetired()
            validate_task_transition(
                task["state"],
                target,
                waiting_reason=str(waiting_reason) if waiting_reason else None,
            )
            version = (
                int(task["state_version"])
                if expected_version is None
                else expected_version
            )
            fields: dict[str, Any] = {
                "state": target,
                "waiting_reason": str(waiting_reason) if waiting_reason else None,
                **extra_fields,
            }
            if (
                original_input is not None
            ):  # 只在给了时改（记「那一轮还没确认停下」，0034）
                fields["original_input"] = original_input
            if target in TASK_TERMINAL:
                fields["active_attempt_id"] = None
                fields["active_interaction_id"] = None
                if target is TaskState.REJECTED:
                    fields["rejection"] = reason or {}
            new_version = await self.repo.cas_task(
                task_id, expected_version=version, **fields
            )
            payload = {
                "task_id": task_id,
                "from": task["state"],
                "to": target,
                "waiting_reason": fields["waiting_reason"],
                "reason": reason or {},
            }
            await self.repo.append_event(
                session_id=str(task["session_id"]),
                kind="task",
                event_type="task/state",
                payload=payload,
                task_id=task_id,
            )
            wheel = wheel_after_task_state(target)
            if wheel is not None:
                session = await self.repo.get_session(
                    str(task["session_id"]), for_update=True
                )
                if (
                    session["active_task_id"] is not None
                    and str(session["active_task_id"]) == task_id
                ):
                    await self.repo.cas_session_wheel(
                        str(task["session_id"]),
                        expected_version=int(session["state_version"]),
                        wheel=wheel,
                        active_task_id=None,
                    )
                    await self.repo.append_event(
                        session_id=str(task["session_id"]),
                        kind="wheel",
                        event_type="wheel/return",
                        payload={
                            "from": "runtime",
                            "to": "user",
                            "task_id": task_id,
                            "final_state": target,
                            # 对话里交回那一行要说清为什么停：打回是根本没开工，不能叫人去看底稿
                            "reason_text": reason_text(target, reason),
                            # 这位专家写不写成稿文件：不写的（只回结构化结果的分身）不叫人去「工作底稿」看
                            # （qwen-005 走查：交回行指向右栏底稿，右栏却是空的）
                            "writes_files": writes_files(task),
                        },
                        task_id=task_id,
                    )
                await self.repo.cancel_pending_interactions(
                    task_id=task_id, reason=f"task {target}"
                )
            if advance_queue and target in TASK_TERMINAL and task.get("project_id"):
                await self._start_next_queued(
                    str(task["project_id"]), lane=lane_of(task["profile_id"])
                )
            return {"task_id": task_id, "state": target, "state_version": new_version}

    async def environment_wait(
        self,
        task_id: str,
        *,
        session_id: str,
        environment_id: str,
        control_revision: int,
        lock: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """核对原任务、原会话及原目录。探测不持锁，恢复与心跳都先锁设备再锁任务。"""
        session = await self.repo.get_session(session_id)
        if (
            str(session.get("environment_id")) != environment_id
            or str(session.get("active_task_id")) != task_id
            or session["wheel"] != Wheel.runtime
            or not session.get("project_id")
        ):
            return None
        owner = str(session["owner_actor_id"])
        environment = await self.repo.get_environment(
            environment_id, owner_actor_id=owner, for_update=lock
        )
        if not link_online(environment):
            return None
        task = await self.repo.get_task(task_id, owner_actor_id=owner, for_update=lock)
        if (
            str(task["session_id"]) != session_id
            or str(task.get("environment_id")) != environment_id
            or task.get("project_id") != session["project_id"]
            or task.get("project_root") != session.get("project_root")
            or task["state"] != TaskState.WAITING
            or task.get("waiting_reason") != WaitingReason.ENVIRONMENT
            or task["paused_at"] is not None
            or task["control_revision"] != control_revision
            or task.get("cancel_requested_at") is not None
            or task.get("active_attempt_id") is not None
            or task.get("active_interaction_id") is not None
        ):
            return None
        project = await self.repo.get_project(
            str(session["project_id"]), owner_actor_id=owner
        )
        if (
            project.get("archived_at")
            or not matches_project_directory(session, project)
            or not workspace_allowed(environment, project["workspace_root"])
        ):
            return None
        return task, session

    async def resume_environment(
        self,
        task_id: str,
        *,
        session_id: str,
        environment_id: str,
        control_revision: int,
    ) -> bool:
        """runner 已核对执行环境 ready。恢复与排队同一事务，重复/取消竞争只生效一次。"""
        async with self.repo.transaction():
            waiting = await self.environment_wait(
                task_id,
                session_id=session_id,
                environment_id=environment_id,
                control_revision=control_revision,
                lock=True,
            )
            if waiting is None:
                return False
            task, session = waiting
            await self.transition(
                task_id,
                TaskState.QUEUED,
                expected_version=int(task["state_version"]),
                reason={
                    "environment_id": environment_id,
                    "execution_environment": "ready",
                },
            )
            await self.repo.enqueue_command(
                session_id=session_id,
                sandbox_id=str(session["sandbox_id"]),
                kind="task.drive",
                payload={"task_id": task_id, "resumed": True},
            )
            return True

    async def resume_data(self, task_id: str) -> bool:
        """等数据的委托数据齐了、钉好了（DataWaiter 与钉住同一事务调）：回到核验、
        排上驾驶。委托不在等数据（还没走到、已取消）就什么也不做——还没走到的，核验时
        看到清单已就绪会直接往下走。"""
        async with self.repo.transaction():
            task = await self.repo.get_task(task_id, for_update=True)
            if (
                task["state"] != TaskState.WAITING
                or task.get("waiting_reason") != WaitingReason.DATA
                or task.get("cancel_requested_at") is not None
            ):
                return False
            session = await self.repo.get_session(str(task["session_id"]))
            await self.transition(
                task_id,
                TaskState.VALIDATING,
                expected_version=int(task["state_version"]),
                reason={"data": "ready"},
            )
            if task.get("paused_at"):
                return True
            await self.repo.enqueue_command(
                session_id=str(task["session_id"]),
                sandbox_id=str(session["sandbox_id"]),
                kind="task.drive",
                payload={"task_id": task_id, "resumed": True},
            )
            return True

    async def fail_waiting_data(self, task_id: str, message: str) -> bool:
        """必填的数据没取到、确认过期、数据服务拒绝：等数据的委托失败，说清缺什么。
        还没走到等数据的，核验时看到清单失败会打回（TaskRuntime），这里不动。"""
        async with self.repo.transaction():
            task = await self.repo.get_task(task_id, for_update=True)
            if (
                task["state"] != TaskState.WAITING
                or task.get("waiting_reason") != WaitingReason.DATA
            ):
                return False
            await self.transition(
                task_id,
                TaskState.FAILED,
                expected_version=int(task["state_version"]),
                reason={"code": "data_unavailable", "message": message[:500]},
            )
            return True

    async def request_cancel(
        self,
        task_id: str,
        *,
        owner_actor_id: str,
        retired_reason: str | None = None,
        control: commission_control.CancelRequest | Literal["runtime"],
    ) -> dict[str, Any]:
        """取消意图先持久化（AT-13），同一事务里直接收成「已取消」，不等推它的程序来落实（0034 §三.1）。

        开着的那一轮尝试不论委托在跑还是在等，都一起关掉；撤权轮费用未核实仍保留预留，
        其它既有取消路径沿用原释放方式。
        同一事务记录控制决定并按已核实的原回合排中断。推它的程序若还活着，这一轮跑完撞上终态就只补记花费（`record_late_cost`）。
        Codex 里那一轮可能还在跑（在跑、或等着那一轮里的审批与反问）：项目先不放行下一位（`turn_open`），
        等那一轮确认结束（`release_turn`），最多 TURN_HOLD_SECONDS。
        """
        async with self.repo.transaction():
            # Serialize with dispatch before choosing the attempt to close.
            # Reading the active ID before locking could miss a just-opened turn.
            task = await self.repo.get_task(
                task_id, owner_actor_id=owner_actor_id, for_update=True
            )
            history = await commission_control.decisions(self.repo, task)
            # Trial expiry and withdrawal are authorized by the running business.
            # The owner endpoint always supplies its original signed-off snapshot.
            runtime = control == "runtime"
            body = (
                commission_control.CancelRequest(
                    operation_id=uuid.uuid4(),
                    snapshot=commission_control.snapshot(task),
                    revision=task["control_revision"],
                    action="cancel",
                )
                if control == "runtime"
                else control
            )
            request, replay = commission_control.bind_request(task, history, body)
            if replay is not None:
                return replay
            attempt = (
                await self.repo.get_attempt(
                    str(task["active_attempt_id"]), for_update=True
                )
                if task.get("active_attempt_id") is not None
                else None
            )
            if TaskState(task["state"]) in TASK_TERMINAL:
                if not runtime:
                    raise StaleStateVersion("This commission has already ended")
                return {
                    "task_id": task_id,
                    "state": task["state"],
                    "cancel_requested": False,
                }
            await self.repo.cas_task(
                task_id,
                expected_version=int(task["state_version"]),
                cancel_requested_at=datetime.now(UTC),
                cancel_requested_by=owner_actor_id,
            )
            await self.repo.append_event(
                session_id=str(task["session_id"]),
                kind="task",
                event_type="task/cancel_requested",
                payload={"task_id": task_id},
                task_id=task_id,
            )
            state = TaskState(task["state"])
            probe = ((attempt or {}).get("refs") or {}).get("formal_model_probe") or {}
            model_live = (
                is_formal_model(task)
                and bool(probe)
                and not probe.get("not_started")
                and not probe.get("stop_confirmed")
            )
            live = not uses_host_driver(task) and (
                state is TaskState.RUNNING
                or model_live
                or await self._waits_on_codex(task)
            )
            if (
                attempt is not None
                and str(attempt["id"]) == str(task.get("active_attempt_id"))
                and attempt["status"] not in ATTEMPT_TERMINAL
            ):
                refs = attempt.get("refs") or {}
                if refs.get("kind") == "formal_orchestration_step" and refs.get(
                    "instruction_quote"
                ):
                    from app.application.workbench.instruction_leaf import (
                        cancel_leaf_call,
                    )

                    await cancel_leaf_call(self.repo, owner_actor_id, attempt)
                await self.attempt_transition(
                    str(attempt["id"]),
                    AttemptState.CANCELLED,
                    failure_code="cancelled",
                    **_unresolved_usage(attempt),
                )
            closed = await commission_control.close_unsent(self.repo, task)
            done = await self.transition(
                task_id,
                TaskState.CANCELLED,
                reason={"by": "platform", "code": retired_reason}
                if retired_reason
                else {"by": "user"},
                original_input=(
                    _turn_open(task, task.get("active_attempt_id")) if live else None
                ),
            )
            if is_formal_host(task):
                from app.application.workbench.formal_recursive_runtime import (
                    settle_ancestors,
                )
                from app.domain.workbench.formal_execution import (
                    recursive_plan,
                    snapshot_for_task,
                )

                try:
                    snapshot = snapshot_for_task(task)
                except (ValueError, TypeError):
                    # Cancellation must remain possible for an invalid frozen snapshot.
                    snapshot = None
                if snapshot is not None and recursive_plan(snapshot):
                    await settle_ancestors(
                        self.repo, task, snapshot, outcome="cancelled"
                    )
            return await commission_control.record_cancel(
                self.repo,
                task,
                attempt,
                request,
                {
                    **done,
                    "cancel_requested": True,
                    "interrupt": not uses_host_driver(task)
                    and (live or state is TaskState.WAITING),
                },
                live=live,
                closed=closed,
                reason=retired_reason,
                runtime=runtime,
            )

    async def end_turn_waits(
        self, task_id: str, *, attempt_id: str | None = None
    ) -> bool:
        """推它的那一轮结束了（做完、超时、出错）：那一轮里开的、还没人答的审批与提问作废，委托从等待
        回到在跑，推它的程序接着按这一轮的结果走（重做、交人或结束）。委托级的等待（开步前的提问、
        交人、追加预算）不动。不这样做，问题挂着、委托停在等待，谁也推不动（2026-10-19 K19 第 2 稿）。
        """
        async with self.repo.transaction():
            task = await self.repo.get_task(task_id, for_update=True)
            if (
                attempt_id is not None
                and str(task.get("active_attempt_id")) != attempt_id
            ):
                return False  # A late reply must not dismiss a newer turn's ask.
            if not await self._waits_on_codex(task):
                return False
            await self.repo.cancel_pending_interactions(
                task_id=task_id, reason="the turn ended before it was answered"
            )
            await self.transition(
                task_id,
                TaskState.QUEUED,
                reason={"turn_ended": True},
                active_interaction_id=None,
            )
            await self.transition(task_id, TaskState.RUNNING)
            return True

    async def _waits_on_codex(self, task: dict[str, Any]) -> bool:
        """委托在等 Codex 那一轮里的请求（审批、反问，交互带 request_id）：那一轮还开着。"""
        if task["state"] != TaskState.WAITING:
            return False
        waits = await self.repo.task_waits(str(task["id"]))
        return bool(waits) and all(
            (
                row["request_id"]
                or (
                    row.get("capability_call_id")
                    and row.get("thread_id")
                    and row.get("turn_id")
                )
            )
            and (
                row["attempt_id"] is None
                or row["attempt_id"] == task.get("active_attempt_id")
            )
            for row in waits
        )

    async def release_turn(
        self, task_id: str, *, expired: bool = False, attempt_id: str | None = None
    ) -> bool:
        """Codex 里那一轮确认结束了（推它的程序这一轮跑完、收尾时确认停下），或等过了 TURN_HOLD_SECONDS：
        放开项目、放行下一位（0034 §三.1）。等过时限的记一条「费用待核对」——那一轮花了多少拿不到了。"""
        async with self.repo.transaction():
            task = await self.repo.get_task(task_id, for_update=True)
            original = dict(task["original_input"])
            context = dict(original.get("client_context") or {})
            hold = context.pop("turn_open", None)
            if hold is None:
                return False
            if attempt_id is not None and hold.get("attempt_id") != attempt_id:
                return False  # An old reply cannot release a later live turn.
            original["client_context"] = context
            await self.repo.cas_task(
                task_id,
                expected_version=int(task["state_version"]),
                original_input=original,
            )
            if expired:
                await self.repo.append_event(
                    session_id=str(task["session_id"]),
                    kind="task",
                    event_type="turn/hold_expired",
                    payload={
                        "attempt_id": hold.get("attempt_id"),
                        "since": hold.get("since"),
                        "cost": "unknown",
                    },
                    task_id=task_id,
                )
            if task.get("project_id"):
                await self._start_next_queued(
                    str(task["project_id"]), lane=lane_of(task["profile_id"])
                )
            return True

    async def observe_pending_usage(
        self,
        task_id: str,
        *,
        attempt_id: str,
        turn_id: str,
        estimated_cost: Decimal | None,
        tokens: dict | None,
    ) -> None:
        """A trusted driver reports partial usage after cancellation, not a final bill."""
        if not turn_id or (estimated_cost is not None and estimated_cost < 0):
            raise ValueError(
                "Pending usage requires a turn and nonnegative reported cost"
            )
        async with self.repo.transaction():
            task = await self.repo.get_task(task_id, for_update=True)
            attempt = await self.repo.get_attempt(attempt_id, for_update=True)
            if str(attempt["task_id"]) != task_id:
                raise IdempotencyConflict(
                    "Pending usage attempt belongs to another task"
                )
            refs = dict(attempt.get("refs") or {})
            if refs.get("instruction_quote"):
                raise IdempotencyConflict(
                    "Instruction metering requires its final provider receipt"
                )
            pending = refs.get("usage_pending")
            if not pending:
                return
            if any(
                value is not None and value != turn_id
                for value in (pending.get("turn_id"), refs.get("runtime_turn_id"))
            ):
                raise IdempotencyConflict("Pending usage belongs to another turn")
            held = Decimal(str(pending["reserved"]))
            wanted = max(held, estimated_cost or Decimal("0"))
            observed = {
                "turn_id": turn_id,
                "estimated_cost": str(estimated_cost)
                if estimated_cost is not None
                else None,
                "tokens": tokens or {},
                "complete": False,
            }
            if (
                observed == refs.get("usage_observed")
                and wanted == held
                and pending.get("turn_id") == turn_id
            ):
                return
            refs["runtime_turn_id"] = turn_id
            refs["usage_observed"] = observed
            refs["usage_pending"] = {
                **pending,
                "turn_id": turn_id,
                "reserved": str(wanted),
                "reported_cost": observed["estimated_cost"],
            }
            await self.repo.update_attempt(attempt_id, refs=refs)
            budget = _budget(task)
            if wanted > held:
                budget.reserved += wanted - held
                await self.repo.ledger_append(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    entry="reserve",
                    amount=wanted - held,
                    note="late partial usage awaiting final reconciliation",
                )
                await self.repo.cas_task(
                    task_id,
                    expected_version=int(task["state_version"]),
                    budget=budget.as_json(),
                )
            await self.repo.append_event(
                session_id=str(task["session_id"]),
                kind="task",
                event_type="attempt/usage_pending",
                payload={
                    "attempt_id": attempt_id,
                    "turn_id": turn_id,
                    "reported_cost": observed["estimated_cost"],
                    "complete": False,
                },
                task_id=task_id,
                attempt_id=attempt_id,
            )

    async def record_late_cost(
        self,
        task_id: str,
        *,
        attempt_id: str,
        consumed: Decimal,
        tokens: dict | None,
        turn_id: str | None,
        not_started: bool = False,
    ) -> None:
        """委托已被别人收尾（取消、测试超时、对账）之后，推它的程序这一轮才跑完：花掉的钱补记上（0034 §三.1）。

        普通已关闭尝试的预留已经退了；usage_pending 尝试仍保留自己的预留，只有精确轮次的完整费用
        回执才能结清（包括已确认零费用）。不能把迟到的部分 usage 通知当完整回执。按轮次去重，不改状态。
        """
        if consumed < 0:
            raise ValueError("Consumption cannot be negative")
        if not_started and (consumed != 0 or turn_id is not None):
            raise ValueError(
                "An unstarted turn cannot have consumption or a turn identity"
            )
        async with self.repo.transaction():
            task = await self.repo.get_task(task_id, for_update=True)
            attempt = await self.repo.get_attempt(attempt_id, for_update=True)
            if str(attempt["task_id"]) != task_id:
                raise IdempotencyConflict("late cost attempt belongs to another task")
            refs = attempt.get("refs") or {}
            if refs.get("instruction_quote"):
                bill = refs.get("instruction_usage")
                if (
                    not bill
                    or not_started
                    or turn_id != bill["turn_id"]
                    or consumed != Decimal(bill["amount"])
                    or tokens != bill["tokens"]
                    or attempt["status"] not in ATTEMPT_TERMINAL
                ):
                    raise IdempotencyConflict(
                        "Instruction cost requires its final provider receipt"
                    )
            if turn_id and turn_id in (attempt.get("turn_ids") or []):
                return  # 这一轮已经记过：同一笔花费只记一次（重复回报、重试）
            pending = refs.get("usage_pending")
            if (
                pending
                and not_started
                and (
                    pending.get("turn_id") is not None
                    or refs.get("runtime_turn_id") is not None
                )
            ):
                raise IdempotencyConflict(
                    "An observed turn cannot be declared unstarted"
                )
            if (
                pending
                and not not_started
                and (not turn_id or pending.get("turn_id") != turn_id)
            ):
                raise IdempotencyConflict(
                    "Pending usage requires its exact recorded turn"
                )
            if not consumed and not pending:
                return
            held = Decimal(str(pending["reserved"])) if pending else Decimal("0")
            if pending:
                refs.pop("usage_pending")
                refs["usage_reconciled"] = {"turn_id": turn_id, "amount": str(consumed)}
                if not_started:
                    refs["usage_reconciled"]["not_started"] = True
            await self.repo.update_attempt(
                attempt_id,
                budget_consumed={
                    "amount": str(
                        Decimal(str(attempt["budget_consumed"].get("amount", "0")))
                        + consumed
                    ),
                    "tokens": tokens or {},
                },
                **({"turn_ids": [*attempt["turn_ids"], turn_id]} if turn_id else {}),
                **({"refs": refs} if pending else {}),
            )
            budget = _budget(task)
            budget.used += consumed
            if held:
                if held < 0 or held > budget.reserved:
                    raise IdempotencyConflict(
                        "Pending usage reservation is inconsistent"
                    )
                budget.reserved -= held
                await self.repo.ledger_append(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    entry="release",
                    amount=held,
                    note="pending usage reconciled",
                )
            await self.repo.settle_task_budget(
                task_id,
                expected_version=int(task["state_version"]),
                budget=budget.as_json(),
            )
            test_run = await self.repo.test_run_for_task(task_id)
            if test_run is not None:
                await self.repo.reconcile_test_run_spent(test_run["run_id"])
            await self.repo.ledger_append(
                task_id=task_id,
                attempt_id=attempt_id,
                entry="consume",
                amount=consumed,
                model_turn_id=turn_id,
                tokens=tokens or {},
            )
            await self.repo.append_event(
                session_id=str(task["session_id"]),
                kind="task",
                event_type="attempt/late_cost",
                payload={
                    "attempt_id": attempt_id,
                    "consumed": str(consumed),
                    "turn_id": turn_id,
                },
                task_id=task_id,
                attempt_id=attempt_id,
            )

    # ---------------- Attempt ----------------
    async def open_attempt(
        self,
        task_id: str,
        *,
        step_id: str | None,
        step_version: str | None,
        role: AttemptRole = AttemptRole.execute,
        human_role: str,
        ai_role: ExecutionDuty,
        input_artifact_versions: list | None = None,
        reserve: Decimal = Decimal("0"),
        meta: dict | None = None,
    ) -> dict[str, Any]:
        async with self.repo.transaction():
            task = await self.repo.get_task(task_id, for_update=True)
            if commission_control.held(task):
                raise commission_control.ScheduleChanged()
            if legacy_match(task["profile_id"], task.get("profile_version")):
                raise LegacyMatchRetired()
            if retired_fixed_task(task):
                raise KnowbotInvalid("Fixed v2 expert execution has been retired")
            if task["active_attempt_id"] is not None:
                raise StaleStateVersion(
                    "task already has an active attempt (phase 1 forbids parallel attempts)",
                    task_id=task_id,
                )
            budget = _budget(task)
            (await self.repo.commission_budget(task_id)).authorize(budget, reserve)
            attempt_id = str(uuid.uuid4())
            # The transaction may have started while a previous driver still held
            # the task lock. Use the same clock as started_at/ended_at after admission.
            created_at = datetime.now(UTC)
            if meta and {
                "agent_dispatch",
                "execution_tools",
                "human_role",
                "ai_role",
                "role_version",
                "planned_model",
            }.intersection(meta):
                raise StaleStateVersion(
                    "Assignment belongs to the collaboration runtime"
                )
            assignment = await collaboration_runtime.runtime.attempt_assignment(
                self.repo,
                task,
                role,
                meta or {},
                human_role=human_role,
                ai_role=ai_role,
            )
            await self.repo.insert_attempt(
                {
                    "id": attempt_id,
                    "created_at": created_at,
                    "updated_at": created_at,
                    "task_id": task_id,
                    "session_id": str(task["session_id"]),
                    "thread_id": task["thread_id"],
                    "environment_id": str(task["environment_id"])
                    if task["environment_id"]
                    else None,
                    "role": role,
                    "arm": 0,
                    "step_id": step_id,
                    "step_version": step_version,
                    "input_artifact_versions": input_artifact_versions or [],
                    "turn_ids": [],
                    "status": AttemptState.CREATED,
                    "budget_allocated": {"amount": str(reserve)},
                    "budget_consumed": {},
                    "output_artifacts": [],
                    "refs": {**(meta or {}), **assignment},
                    "codex_version": (meta or {}).get("codex_version"),
                    "agent_version": (meta or {}).get("agent_version"),
                    "model": (meta or {}).get("model"),
                    "model_provider": (meta or {}).get("model_provider"),
                }
            )
            budget.reserved += reserve
            fields: dict[str, Any] = {
                "active_attempt_id": attempt_id,
                "budget": budget.as_json(),
            }
            if TaskState(task["state"]) is TaskState.QUEUED:
                validate_task_transition(task["state"], TaskState.RUNNING)
                fields["state"] = TaskState.RUNNING
                fields["waiting_reason"] = None
            await self.repo.cas_task(
                task_id, expected_version=int(task["state_version"]), **fields
            )
            if reserve:
                await self.repo.ledger_append(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    entry="reserve",
                    amount=reserve,
                )
            await self.repo.append_event(
                session_id=str(task["session_id"]),
                kind="task",
                event_type="attempt/opened",
                payload={
                    "attempt_id": attempt_id,
                    "step_id": step_id,
                    "role": role,
                    **assignment,
                },
                task_id=task_id,
                attempt_id=attempt_id,
            )
            if "state" in fields:
                await self.repo.append_event(
                    session_id=str(task["session_id"]),
                    kind="task",
                    event_type="task/state",
                    payload={
                        "task_id": task_id,
                        "from": task["state"],
                        "to": TaskState.RUNNING,
                    },
                    task_id=task_id,
                )
            return {"attempt_id": attempt_id, "task_id": task_id}

    async def attempt_transition(
        self,
        attempt_id: str,
        target: AttemptState | str,
        *,
        consumed: Decimal = Decimal("0"),
        tokens: dict | None = None,
        failure_code: str | None = None,
        retryable: bool | None = None,
        turn_id: str | None = None,
        output_artifacts: list | None = None,
        usage_pending: bool = False,
        pending_cost: Decimal | None = None,
    ) -> dict[str, Any]:
        target = AttemptState(target)
        if usage_pending and (target not in ATTEMPT_TERMINAL or consumed != 0):
            raise ValueError(
                "Unknown usage can only close an attempt without a consumption claim"
            )
        if pending_cost is not None and (not usage_pending or pending_cost < 0):
            raise ValueError(
                "Reported pending cost requires unknown usage and a nonnegative amount"
            )
        async with self.repo.transaction():
            # Attempt ownership is immutable; peek only to identify the task,
            # then take task -> attempt locks like dispatch, cancel and recovery.
            peek = await self.repo.get_attempt(attempt_id)
            task = await self.repo.get_task(str(peek["task_id"]), for_update=True)
            attempt = await self.repo.get_attempt(attempt_id, for_update=True)
            validate_attempt_transition(attempt["status"], target)
            refs = attempt.get("refs") or {}
            if refs.get("instruction_quote") and not refs.get("instruction_request"):
                if consumed or tokens is not None or target == AttemptState.COMPLETED:
                    raise IdempotencyConflict(
                        "Instruction request has not been dispatched"
                    )
                usage_pending, pending_cost = False, None
            if refs.get("instruction_request"):
                if consumed or tokens is not None:
                    raise IdempotencyConflict(
                        "Instruction cost requires its provider receipt"
                    )
                if target in ATTEMPT_TERMINAL:
                    turn_id = refs["instruction_request"]["turn_id"]
                    bill = refs.get("instruction_usage")
                    if target == AttemptState.COMPLETED and bill is None:
                        raise IdempotencyConflict(
                            "Instruction has no final provider usage"
                        )
                    usage_pending = bill is None
                    pending_cost = None
                    if bill is not None:
                        consumed, tokens = Decimal(bill["amount"]), bill["tokens"]
            fields: dict[str, Any] = {"status": target}
            if turn_id and not usage_pending:
                fields["turn_ids"] = [*attempt["turn_ids"], turn_id]
            if target is AttemptState.RUNNING and attempt["started_at"] is None:
                fields["started_at"] = datetime.now(UTC)
            if target in ATTEMPT_TERMINAL:
                fields["ended_at"] = datetime.now(UTC)
                fields["failure_code"] = failure_code
                fields["retryable"] = retryable
                if output_artifacts is not None:
                    fields["output_artifacts"] = output_artifacts
            budget = _budget(task)
            task_fields: dict[str, Any] = {}
            if consumed or (
                target in ATTEMPT_TERMINAL and refs.get("instruction_usage")
            ):
                reserved = max(
                    Decimal("0"),
                    Decimal(str(attempt["budget_allocated"].get("amount", "0")))
                    - Decimal(str(attempt["budget_consumed"].get("amount", "0"))),
                )
                budget.used += consumed
                budget.reserved = max(
                    Decimal("0"), budget.reserved - min(consumed, reserved)
                )
                fields["budget_consumed"] = {
                    "amount": str(
                        Decimal(str(attempt["budget_consumed"].get("amount", "0")))
                        + consumed
                    ),
                    "tokens": tokens or {},
                }
                await self.repo.ledger_append(
                    task_id=str(task["id"]),
                    attempt_id=attempt_id,
                    entry="consume",
                    amount=consumed,
                    model_turn_id=turn_id,
                    tokens=tokens or {},
                )
            if target in ATTEMPT_TERMINAL:
                leftover = (
                    Decimal(str(attempt["budget_allocated"].get("amount", "0")))
                    - Decimal(str(attempt["budget_consumed"].get("amount", "0")))
                    - consumed
                )
                if usage_pending:
                    held = max(Decimal("0"), leftover, pending_cost or Decimal("0"))
                    extra = held - max(Decimal("0"), leftover)
                    if extra:
                        budget.reserved += extra
                        await self.repo.ledger_append(
                            task_id=str(task["id"]),
                            attempt_id=attempt_id,
                            entry="reserve",
                            amount=extra,
                            note="reported usage awaiting final reconciliation",
                        )
                    fields["refs"] = {
                        **(attempt.get("refs") or {}),
                        "usage_pending": {
                            "turn_id": turn_id,
                            "reserved": str(held),
                            **({"tokens": tokens} if tokens else {}),
                            **(
                                {"reported_cost": str(pending_cost)}
                                if pending_cost is not None
                                else {}
                            ),
                        },
                    }
                elif leftover > 0 and budget.reserved > 0:
                    rel = min(leftover, budget.reserved)
                    budget.reserved -= rel
                    await self.repo.ledger_append(
                        task_id=str(task["id"]),
                        attempt_id=attempt_id,
                        entry="release",
                        amount=rel,
                    )
                task_fields["active_attempt_id"] = None
            task_fields["budget"] = budget.as_json()
            await self.repo.update_attempt(attempt_id, **fields)
            version = await self.repo.cas_task(
                str(task["id"]),
                expected_version=int(task["state_version"]),
                **task_fields,
            )
            await self.repo.append_event(
                session_id=str(task["session_id"]),
                kind="task",
                event_type="attempt/state",
                payload={
                    "attempt_id": attempt_id,
                    "from": attempt["status"],
                    "to": target,
                    "failure_code": failure_code,
                    "consumed": None if usage_pending else str(consumed),
                    **({"cost_status": "pending"} if usage_pending else {}),
                },
                task_id=str(task["id"]),
                attempt_id=attempt_id,
            )
            if refs.get("kind") == "formal_orchestration_step":
                from app.application.workbench.delegation_receipts import record_state

                await record_state(
                    self.repo,
                    task,
                    attempt,
                    target,
                    output_artifacts,
                    failure_code,
                    consumed,
                    usage_pending,
                )
            # 预算硬停：Attempt 超限 → Task WAITING(RESOURCE)，追加须用户批准（C-A10、AT-12）
            if target is AttemptState.BUDGET_EXCEEDED:
                await self.repo.flush()
                await self._enter_waiting_resource(str(task["id"]), version)
            return {
                "attempt_id": attempt_id,
                "status": target,
                "task_state_version": version,
            }

    async def _enter_waiting_resource(self, task_id: str, version: int) -> None:
        task = await self.repo.get_task(task_id, for_update=True)
        validate_task_transition(
            task["state"], TaskState.WAITING, waiting_reason=WaitingReason.RESOURCE
        )
        token = secrets.token_urlsafe(32)
        iid = await self.repo.insert_interaction(
            session_id=str(task["session_id"]),
            task_id=task_id,
            attempt_id=None,
            kind="resource",
            prompt=InteractionPrompt(
                title="预算已用尽",
                question="是否追加预算继续？",
                options=[
                    {"id": "topup", "label": "追加"},
                    {"id": "stop", "label": "停止"},
                ],
                subject={"budget": task["budget"]},
            ).model_dump(),
            subject_digest=None,
            token=token,
            target_state_version=version + 1,
            expires_at=datetime.now(UTC) + INTERACTION_TTL,
        )
        await self.repo.cas_task(
            task_id,
            expected_version=version,
            state=TaskState.WAITING,
            waiting_reason=WaitingReason.RESOURCE,
            active_interaction_id=iid,
        )
        await self.repo.append_event(
            session_id=str(task["session_id"]),
            kind="task",
            event_type="task/state",
            payload={
                "task_id": task_id,
                "from": task["state"],
                "to": TaskState.WAITING,
                "waiting_reason": WaitingReason.RESOURCE,
            },
            task_id=task_id,
        )
        await self.repo.append_event(
            session_id=str(task["session_id"]),
            kind="interaction",
            event_type="interaction/opened",
            payload={"interaction_id": iid, "kind": "resource", "token": token},
            task_id=task_id,
        )

    # ---------------- Interaction ----------------
    async def open_interaction(
        self,
        task_id: str,
        *,
        kind: str,
        prompt: InteractionPrompt,
        waiting_reason: WaitingReason,
        attempt_id: str | None = None,
        subject_digest: str | None = None,
        ttl: timedelta = INTERACTION_TTL,
    ) -> dict[str, Any]:
        """Task 进 WAITING 与创建 Interaction 同一提交（state-machine.md「WAITING 与 Interaction」）。令牌只在事件里出现一次，表里只存哈希。"""
        async with self.repo.transaction():
            task = await self.repo.get_task(task_id, for_update=True)
            additional = task["state"] == TaskState.WAITING
            if additional:
                waits = await self.repo.task_waits(task_id)
                request_id = prompt.subject.get("request_id")
                upcoming = {
                    "request_id": str(request_id) if request_id is not None else None,
                    "capability_call_id": prompt.subject.get("capability_call_id"),
                    "thread_id": prompt.subject.get("threadId"),
                    "turn_id": prompt.subject.get("turnId"),
                    "attempt_id": task["active_attempt_id"],
                    "session_id": task["session_id"],
                    "target_state_version": task["state_version"],
                    "kind": kind,
                }
                if not (
                    waits
                    and _same_turn_waits(task, [*waits, upcoming])
                    and attempt_id == str(task["active_attempt_id"])
                    and waiting_reason in (WaitingReason.INPUT, WaitingReason.APPROVAL)
                ):
                    raise InteractionRejected(
                        "request does not belong to the waiting turn"
                    )
            else:
                validate_task_transition(
                    task["state"], TaskState.WAITING, waiting_reason=waiting_reason
                )
            token = secrets.token_urlsafe(32)
            version = int(task["state_version"])
            iid = await self.repo.insert_interaction(
                session_id=str(task["session_id"]),
                task_id=task_id,
                attempt_id=attempt_id,
                kind=kind,
                prompt=prompt.model_dump(),
                subject_digest=subject_digest,
                token=token,
                target_state_version=version if additional else version + 1,
                expires_at=None
                if kind == "resource_permission"
                else datetime.now(UTC) + ttl,
            )
            if not additional:
                await self.repo.cas_task(
                    task_id,
                    expected_version=version,
                    state=TaskState.WAITING,
                    waiting_reason=waiting_reason,
                    active_interaction_id=iid,
                )
                await self.repo.append_event(
                    session_id=str(task["session_id"]),
                    kind="task",
                    event_type="task/state",
                    payload={
                        "task_id": task_id,
                        "from": task["state"],
                        "to": TaskState.WAITING,
                        "waiting_reason": waiting_reason,
                    },
                    task_id=task_id,
                )
            ev = await self.repo.append_event(
                session_id=str(task["session_id"]),
                kind="interaction",
                event_type="interaction/opened",
                payload={
                    "interaction_id": iid,
                    "kind": kind,
                    "token": token,
                    "prompt": prompt.model_dump(),
                    # 网页的时间线按 subject 画审批卡；放一份在顶层，和自驾那条路一样
                    "subject": prompt.subject,
                    **({"subject_digest": subject_digest} if subject_digest else {}),
                },
                task_id=task_id,
                attempt_id=attempt_id,
            )
            return {"interaction_id": iid, "token": token, "event": ev}

    async def respond_interaction(
        self,
        interaction_id: str,
        *,
        token: str,
        response: dict[str, Any],
        owner_actor_id: str,
        subject_digest: str | None = None,
        target_state_version: int | None = None,
        resume_to: TaskState = TaskState.QUEUED,
    ) -> dict[str, Any]:
        """原子消费（AT-07）：重复、过期、异键、跨 Task、摘要不符一律拒绝；同轮其他请求仍等待，最后一项才允许推进委托。"""
        async with self.repo.transaction():
            it = await self.repo.get_interaction(
                interaction_id, owner_actor_id=owner_actor_id
            )
            task = None
            session = await self.repo.get_session(
                str(it["session_id"]), owner_actor_id=owner_actor_id
            )
            # Task mutations (including late billing and cancellation) lock the task first.
            if it["task_id"] is not None:
                task = await self.repo.get_task(str(it["task_id"]), for_update=True)
            it = await self.repo.get_interaction(
                interaction_id, for_update=True, owner_actor_id=owner_actor_id
            )
            if (
                target_state_version is not None
                and target_state_version != it["target_state_version"]
            ):
                raise StaleStateVersion(
                    "the decision changed while waiting for the task"
                )
            if it["kind"] == "resource_permission":
                raise InteractionRejected(
                    "Use the original resource request", interaction_id=interaction_id
                )
            questions = ((it.get("prompt") or {}).get("subject") or {}).get(
                "questions"
            ) or []
            if it["kind"] == "question" and any(
                q.get("is_secret") or q.get("isSecret") for q in questions
            ):
                raise InteractionRejected(
                    "private answers cannot use a stored question",
                    interaction_id=interaction_id,
                )
            if token_hash(token) != it["token_hash"]:
                raise InteractionRejected(
                    "token mismatch", interaction_id=interaction_id
                )
            if (
                it["subject_digest"] is not None
                and subject_digest != it["subject_digest"]
            ):
                raise InteractionRejected(
                    "subject digest mismatch", interaction_id=interaction_id
                )
            if (
                it["kind"] == "input"
                and ((it.get("prompt") or {}).get("subject") or {}).get("block_code")
                == "model_cost_unverified"
                and response.get("decision") != "stop"
            ):
                raise InteractionRejected(
                    "Unsettled model usage cannot be dispatched again",
                    interaction_id=interaction_id,
                )
            if (
                it["kind"] == "input"
                and ((it.get("prompt") or {}).get("subject") or {}).get("block_code")
                == "file_retry_requires_review"
                and response.get("decision") not in ("stop", "reviewed_rework")
            ):
                raise InteractionRejected(
                    "File review requires an explicit decision",
                    interaction_id=interaction_id,
                )
            if it["kind"] == "tool_approval":
                # Use only the choices issued for this action. Only the runner can
                # construct the internal timeout result, never the browser DTO.
                timeout = response == {"decision": "cancel", "timeout": True}
                decision = response.get("decision")
                from app.domain.workbench.native_approval import (
                    approval_options,
                    business_subject,
                )

                subject = (it.get("prompt") or {}).get("subject") or {}
                business = business_subject(subject)
                field = "value" if business else "id"
                selected = (
                    "accept_read_scope" if response.get("remember_read") else decision
                )
                offered = (
                    (
                        not response.get("remember_read")
                        or (business and decision == "accept")
                    )
                    and (
                        selected != "accept_read_scope"
                        or bool(response.get("remember_read"))
                    )
                    and any(
                        selected == option[field] for option in approval_options(it)
                    )
                )
                if "task_permission_digest" in response and not (
                    decision == "accept"
                    and subject.get("approval_kind") == "codex"
                    and it["task_id"]
                    and it["attempt_id"]
                    and it["subject_digest"]
                    and subject.get("task_permission")
                    and response["task_permission_digest"]
                    == subject["task_permission"]["digest"]
                ):
                    raise InteractionRejected(
                        "Permission scope was not offered",
                        interaction_id=interaction_id,
                    )
                if subject.get("approval_kind") == "codex":
                    from app.domain.workbench.native_approval import (
                        FILE,
                        digest,
                        proposals,
                    )

                    if digest(it["prompt"]) != it["subject_digest"] or not subject.get(
                        "native_binding"
                    ):
                        raise InteractionRejected(
                            "Original request changed", interaction_id=interaction_id
                        )
                    if (
                        it["status"] == "consumed"
                        and response.get("answer_id")
                        and offered
                        and str(it["responded_by"]) == owner_actor_id
                    ):
                        stored = it["response"] or {}
                        if (
                            stored.get("answer_id") == response["answer_id"]
                            and stored != response
                        ):
                            raise InteractionRejected(
                                "An answer identifier cannot change its decision",
                                interaction_id=interaction_id,
                            )
                        if stored.get("answer_id") and stored.get("decision") in (
                            "accept",
                            "decline",
                            "cancel",
                        ):
                            return {
                                "replayed": True,
                                "consumed": True,
                                "interaction_id": interaction_id,
                                "session_id": str(session["id"]),
                                "native_decision": {
                                    "answer_id": stored["answer_id"],
                                    "decision": stored["decision"],
                                },
                            }
                    if (
                        decision == "accept"
                        and offered
                        and subject.get("method") == FILE
                    ):
                        rows = await self.repo.native_change_events(
                            str(session["id"]),
                            subject["threadId"],
                            subject["turnId"],
                            subject["itemId"],
                        )
                        if (
                            not subject.get("changes")
                            or proposals(rows, subject, session.get("project_root"))
                            != subject["changes"]
                        ):
                            raise StaleStateVersion(
                                "File proposal changed. Review the current request."
                            )
                if not timeout and not offered:
                    raise InteractionRejected(
                        "decision not offered for this approval",
                        interaction_id=interaction_id,
                    )
            remaining = []
            if task is not None:
                if task.get("paused_at") and (
                    not commission_control.clarification(it)
                    or response.get("decision") not in (None, "answer")
                ):
                    raise InteractionRejected(
                        "Resume the commission before making this decision"
                    )
                waits = await self.repo.task_waits(str(task["id"]))
                current = any(str(w["id"]) == interaction_id for w in waits)
                sole_wait = (
                    len(waits) == 1
                    and str(task["active_interaction_id"]) == interaction_id
                )
                if (
                    not current
                    or task["state"] != TaskState.WAITING
                    or (not sole_wait and not _same_turn_waits(task, waits))
                ):
                    raise InteractionRejected(
                        "interaction does not belong to the task's current wait",
                        interaction_id=interaction_id,
                    )
                if it["target_state_version"] is not None and int(
                    task["state_version"]
                ) != int(it["target_state_version"]):
                    raise InteractionRejected(
                        "task moved on since this interaction was opened",
                        interaction_id=interaction_id,
                    )
                remaining = [w for w in waits if str(w["id"]) != interaction_id]
            if not await self.repo.consume_interaction(
                interaction_id, response=response, responded_by=owner_actor_id
            ):
                raise InteractionRejected(
                    "interaction already consumed, expired or cancelled",
                    interaction_id=interaction_id,
                )
            result: dict[str, Any] = {
                "interaction_id": interaction_id,
                "session_id": str(session["id"]),
                "consumed": True,
            }
            if task is not None:
                await self.repo.append_event(
                    session_id=str(task["session_id"]),
                    kind="interaction",
                    event_type="interaction/consumed",
                    payload={
                        "interaction_id": interaction_id,
                        "kind": it["kind"],
                        "response": response,
                    },
                    task_id=str(task["id"]),
                )
                if remaining:
                    next_wait = remaining[0]
                    await self.repo.point_to_wait(
                        str(task["id"]),
                        version=task["state_version"],
                        interaction_id=str(next_wait["id"]),
                        waiting_reason=WaitingReason.APPROVAL
                        if next_wait["kind"] == "tool_approval"
                        else WaitingReason.INPUT,
                    )
                    return {
                        **result,
                        "state": TaskState.WAITING,
                        "state_version": task["state_version"],
                    }
                from app.application.workbench.formal_review_rework import (
                    ADJUDICATE,
                    CHANGE_ROUTE,
                    resolve_decision,
                )

                if it["kind"] in (ADJUDICATE, CHANGE_ROUTE):
                    result.update(await resolve_decision(self, task, it, response))
                    return result
                if it["kind"] == "resource":
                    if response.get("decision") not in ("topup", "stop"):
                        raise InteractionRejected(
                            "choose whether to top up or stop",
                            interaction_id=interaction_id,
                        )
                    if response["decision"] == "topup":
                        amount = str(response.get("amount", ""))
                        if (
                            not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,6})?", amount)
                            or Decimal(amount) <= 0
                        ):
                            raise InteractionRejected(
                                "a positive top-up amount is required",
                                interaction_id=interaction_id,
                            )
                        budget = _budget(task)
                        await self.repo.increase_commission_limit(
                            str(task["id"]), Decimal(amount)
                        )
                        budget.limit = (budget.limit or Decimal("0")) + Decimal(amount)
                        await self.repo.cas_task(
                            str(task["id"]),
                            expected_version=int(task["state_version"]),
                            budget=budget.as_json(),
                            active_interaction_id=None,
                        )
                        await self.repo.ledger_append(
                            task_id=str(task["id"]),
                            attempt_id=None,
                            entry="topup",
                            amount=Decimal(str(response["amount"])),
                            actor_id=owner_actor_id,
                        )
                        result.update(
                            await self.transition(
                                str(task["id"]),
                                TaskState.QUEUED,
                                reason={"topup": str(response["amount"])},
                            )
                        )
                    else:
                        await self.repo.cas_task(
                            str(task["id"]),
                            expected_version=int(task["state_version"]),
                            active_interaction_id=None,
                        )
                        result.update(
                            await self.transition(
                                str(task["id"]),
                                TaskState.FAILED,
                                reason={"budget": "user declined top-up"},
                            )
                        )
                else:
                    await self.repo.cas_task(
                        str(task["id"]),
                        expected_version=int(task["state_version"]),
                        active_interaction_id=None,
                    )
                    if response.get("decision") == "stop" and (
                        (it.get("prompt") or {}).get("subject") or {}
                    ).get("out_of_scope"):
                        # 专家说不归它、用户也说不做了：这件委托是取消，不是失败（账 130）
                        result.update(
                            await self.transition(
                                str(task["id"]),
                                TaskState.CANCELLED,
                                reason={
                                    "interaction": interaction_id,
                                    "by": "user",
                                    "code": "out_of_scope",
                                },
                            )
                        )
                    elif response.get("decision") == "stop":
                        result.update(
                            await self.transition(
                                str(task["id"]),
                                TaskState.FAILED,
                                reason={
                                    "interaction": interaction_id,
                                    "by": "user stopped",
                                },
                            )
                        )
                    else:
                        result.update(
                            await self.transition(
                                str(task["id"]),
                                resume_to,
                                reason={"interaction": interaction_id},
                            )
                        )
            else:
                await self.repo.append_event(
                    session_id=str(session["id"]),
                    kind="interaction",
                    event_type="interaction/consumed",
                    payload={
                        "interaction_id": interaction_id,
                        "kind": it["kind"],
                        "response": response,
                    },
                )
            return result

    # ---------------- 查询 ----------------
    async def task_view(self, task_id: str, *, owner_actor_id: str) -> dict[str, Any]:
        task = await self.repo.get_task(task_id, owner_actor_id=owner_actor_id)
        # Reads for the browser must never expose attempts, execution snapshots
        # or filesystem locations. Child receipts have their own projection.
        return {"task": task_summary(task)}


def task_summary(task: dict[str, Any]) -> dict[str, Any]:
    fields = (
        "id",
        "session_id",
        "project_id",
        "state",
        "state_version",
        "created_at",
        "active_attempt_id",
        "current_step",
        "waiting_reason",
        "active_interaction_id",
    )
    return {key: task[key] for key in fields if key in task}
