"""任务运行时：表驱动的工作流解释器（methods.md「编排就是逐步发 turn」）。不调模型；对用户自己的 Codex thread 逐步发 turn。

一步的循环：开 Attempt（预留预算）→ 组 turn 输入（方法文本 + 上游 Artifact + 输出说明）→ turn/start → 等 turn/completed →
按预算账扣 token → 确定性验收 → 通过：落新版本 Artifact、游标 +1；不通过：按 on_reject 返工 / 回退 / 交人。
崩了重启就从游标与 Artifact 版本续：这里没有任何内存里的必需状态。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from app.application.ports.workbench import WorkbenchStore, WorkbenchStores
from app.application.workbench import collaboration_runtime
from app.application.workbench.acceptance import Verdict, judge, out_of_scope, timed_out
from app.application.workbench.acceptance_numbers import judge_numbers
from app.application.workbench.catalog import (
    SNAPSHOT_SOURCES,
    pack_for_task,
    retirement_code,
)
from app.application.workbench.commission_control import dispatch_attempts
from app.application.workbench.deliverable_check import DeliverableCheck, harden
from app.application.workbench.execution_plan import (
    accepted_results,
    active_method_step,
    execution_for_task,
    is_dynamic,
)
from app.application.workbench.expert_data import holds_task, pending_requests
from app.application.workbench.fixed_plans import accept_fixed_plan
from app.application.workbench.ledger import Ledger
from app.application.workbench.method_planner import MethodPlanner
from app.application.workbench.plan_receipts import catalog_for_task
from app.application.workbench.turn import STEP_TIMEOUT_SECONDS, TurnDriver, TurnResult
from app.domain.workbench import hierarchical_planning as htn
from app.domain.workbench import knowbots
from app.domain.workbench.ai_roles import ROLES
from app.domain.workbench.data_planning import STOP_REASONS
from app.domain.workbench.deliverables import (
    HANDBACK_FILE,
    WRITE_FILE_RULES,
    deliverable_seen,
    handback_rules,
    placed,
    task_folder,
)
from app.domain.workbench.errors import (
    BudgetExhausted,
    MethodInputInvalidated,
    MethodPlanInvalid,
)
from app.domain.workbench.execution_plan import ExecutionPlan
from app.domain.workbench.expert_lookup import STOP_REASONS as LOOKUP_STOP_REASONS
from app.domain.workbench.formal_execution import DIRECT_TASK_SOURCES
from app.domain.workbench.memory import memory_note
from app.domain.workbench.models import InteractionPrompt
from app.domain.workbench.packs import (
    FIND_EXPERT,
    INCUBATE,
    SEALED_INPUT,
    AcceptanceRule,
    ExpertPack,
    Scope,
    StepContract,
    find_pack,
)
from app.domain.workbench.projects import NO_DETOUR
from app.domain.workbench.records import one_line
from app.domain.workbench.states import (
    ATTEMPT_TERMINAL,
    PLATFORM_FAILURE,
    TASK_TERMINAL,
    AttemptState,
    TaskState,
    WaitingReason,
)
from app.domain.workbench.step_progress import STOP_REASONS as STEP_STOP_REASONS
from app.domain.workbench.step_view import RAW_CHARS

log = logging.getLogger(__name__)

# 重做时列出上一次没过的几条，每条最多这么多字
REWORK_FAILURES_SHOWN = 10
REWORK_FAILURE_CHARS = 400
# 第 0 步「定数据」（decisions ⑭）：不在专家的步骤里，不验收、不进游标
DATA_STEP_ID = "data-plan"
DATA_STEP_TITLE = "定数据"
DATA_STEP_RESERVE = Decimal("0.05")
# Preserve the existing method projection until authors provide explicit data hints.
# A shorter arbitrary prefix is not a summary and can remove input requirements.


@dataclass
class StepAssessment:
    verdict: Verdict | None = None
    output_file: str | None = None
    written: bool | None = None
    checked: str | None = None
    error: str | None = None
    planning: dict | None = None
    workspace_sha256: str | None = None


class TaskRuntime:
    def __init__(
        self,
        stores: WorkbenchStores,
        driver: TurnDriver,
        *,
        records: bool = False,
        deliverables: DeliverableCheck | None = None,
        reader: Any = None,
        fixed_as_plan_owners: frozenset[str] = frozenset(),
        capabilities: Any = None,
    ):
        self.stores = stores  # 每次调用开一个工作单元
        self.capabilities = capabilities
        # 名单里的账号，固定专家受理时由平台写计划回执、之后按回执走（SDD 0050）；默认没人
        self.fixed_as_plan_owners = fixed_as_plan_owners
        self.driver = driver
        # 沙箱里配好了读项目记录的工具：每一步的说明里告诉模型有这组工具、委托编号是什么
        self.records = records
        # 成稿硬检查（0022 段 4）：没配就只有软检查
        self.deliverables = deliverables
        # 数值验收 sourced 回查事实编号（0030 §3.3）、quoted 回资料那一页核引文（0036），
        # 都凭委托的运行授权读 knowbase（run_reader.RunReader）：没配就判不过，不放行
        self.reader = reader

    # ---------------- 入口 ----------------
    async def drive(self, task_id: str) -> str:
        """把一个 Task 推到停下为止：终态，或 WAITING（等人 / 等预算 / 等环境）。返回停下时的状态。"""
        return await collaboration_runtime.runtime.drive_task(
            self.stores, task_id, self._drive
        )

    async def _drive(self, task_id: str) -> str:
        from app.domain.workbench.formal_execution import is_formal, is_formal_model

        async with self.stores() as repo:
            formal_task = await repo.get_task(task_id)
            if reason := retirement_code(formal_task):
                stopped = await Ledger(repo).request_cancel(
                    task_id,
                    control="runtime",
                    owner_actor_id=str(formal_task["owner_actor_id"]),
                    retired_reason=reason,
                )
                return stopped["state"]
            formal = (
                is_formal(formal_task)
                or formal_task.get("pack_source") in DIRECT_TASK_SOURCES
            )
        if is_formal_model(formal_task):
            from app.application.workbench.formal_model_execution import (
                FormalModelExecution,
            )

            return await FormalModelExecution(
                self.stores, self.driver, self.capabilities
            ).drive(task_id)
        if formal:
            from app.application.workbench.formal_execution import FormalExecution

            return await FormalExecution(self.stores, self.capabilities)._drive(task_id)
        async with self.stores() as repo:
            led = Ledger(repo)
            task = await repo.get_task(task_id)
            if task["state"] == TaskState.RECEIVED:
                await led.transition(task_id, TaskState.VALIDATING)
                task = await repo.get_task(task_id)
            if task["state"] == TaskState.VALIDATING:
                pack = (
                    catalog_for_task(task) if is_dynamic(task) else pack_for_task(task)
                )
                if pack is None:
                    # 专家还在、只是委托绑的那一版已经下架（升版前建的单）：说清楚，别说成不在范围。
                    # 分身的委托自带快照，不会走到这里
                    gone = (
                        task.get("pack_source") not in SNAPSHOT_SOURCES
                        and find_pack(task["profile_id"]) is not None
                    )
                    await led.transition(
                        task_id,
                        TaskState.REJECTED,
                        reason={
                            "code": "pack_version_gone" if gone else "no_expert_pack",
                            "message": "这个委托按专家的旧版建的，旧版已经换下，请重新请一次专家"
                            if gone
                            else "这个问题不在专家范围，继续自己用 Codex 即可",
                            "version": task["profile_version"],
                        },
                    )
                    return TaskState.REJECTED
                if not task["thread_id"]:
                    await led.transition(
                        task_id,
                        TaskState.REJECTED,
                        reason={
                            "code": "no_thread",
                            "message": "会话还没有 Codex thread",
                        },
                    )
                    return TaskState.REJECTED
                held = await self._data_hold(repo, led, task_id)
                if held is not None:
                    return held
                async with repo.transaction():
                    await repo.cas_task(
                        task_id,
                        expected_version=(await repo.get_task(task_id))[
                            "state_version"
                        ],
                        workflow_version=pack.version,
                        expert_pack_version=pack.version,
                        acceptance_contract={
                            "pack_id": pack.pack_id,
                            **(
                                {"runtime_contract": pack.runtime_contract}
                                if not isinstance(pack, ExpertPack)
                                else {"steps": [st.step_id for st in pack.workflow]}
                            ),
                        },
                    )
                    await led.transition(task_id, TaskState.QUEUED)
                    if (
                        self.fixed_as_plan_owners
                        and not is_dynamic(task)
                        and await repo.subject_of_actor(str(task["owner_actor_id"]))
                        in self.fixed_as_plan_owners
                    ):
                        # SDD 0050：平台按作者顺序写计划回执，之后按回执走；写不了照旧路
                        await accept_fixed_plan(
                            repo,
                            task_id,
                            expected_version=(await repo.get_task(task_id))[
                                "state_version"
                            ],
                        )
        from app.application.workbench.commission_control import held

        while True:
            async with self.stores() as repo:
                current = await repo.get_task(task_id)
                if held(current):
                    return current["state"]
            state = await self._step_once(task_id)
            if state != TaskState.QUEUED:
                return state

    async def _data_hold(self, repo, led: Ledger, task_id: str) -> str | None:
        """清单 v2 的专家：要补采的数据还没齐就进「等数据」（齐了 DataWaiter 送回来）；
        没取到就打回并说清缺什么。锁住清单那一行，和 DataWaiter 不会两边都错过。"""
        async with repo.transaction():
            row = await repo.get_task_resolution(task_id, for_update=True)
            if row is None or row["status"] == "planning":
                return None  # 定数据在第 0 步（_plan_data）
            if row["status"] == "ready" and not holds_task(row):
                return None
            if holds_task(row):
                await led.transition(
                    task_id,
                    TaskState.WAITING,
                    waiting_reason=WaitingReason.DATA,
                    reason=_waiting_reason(row),
                )
                return TaskState.WAITING
            await led.transition(
                task_id,
                TaskState.REJECTED,
                reason={
                    "code": "data_unavailable",
                    "message": str(
                        (row.get("detail") or {}).get("reason") or "要的数据没取到"
                    ),
                },
            )
            return TaskState.REJECTED

    # ---------------- 一步 ----------------

    async def _step_once(self, task_id: str) -> str:
        try:
            return await self._execute_next(task_id)
        except MethodInputInvalidated as exc:
            # Raised only before dispatch, after the opening transaction rolls
            # back. A new bounded proposal must explicitly rebind the input.
            return await MethodPlanner(self.stores, self.driver).run(
                task_id,
                parent_version=int(str(exc.details["plan_version"])),
                adjustment_reason=str(exc),
            )

    async def _execute_next(self, task_id: str) -> str:
        async with self.stores() as repo:
            led = Ledger(repo)
            task = await repo.get_task(task_id)
            if task["state"] not in (TaskState.QUEUED, TaskState.RUNNING):
                return task["state"]
            if task["cancel_requested_at"] is not None:
                return (
                    await led.transition(
                        task_id, TaskState.CANCELLED, reason={"by": "user"}
                    )
                )["state"]
            needs_plan = is_dynamic(task) and task.get("accepted_plan_version") is None
            held = await self._data_hold(repo, led, task_id)
            if held is not None:
                return held
            row = await repo.get_task_resolution(task_id)
            planning = row is not None and row["status"] == "planning"
        if needs_plan:
            return await MethodPlanner(self.stores, self.driver).run(task_id)
        if planning:
            return await self._plan_data(task_id)
        async with self.stores() as repo:
            led = Ledger(repo)
            task = await repo.get_task(task_id)
            view = await execution_for_task(repo, task)
            assert view is not None
            pack = view.pack
            step = pack.step(int(task["current_step"]))
            if step is None:
                return await self._finish(led, repo, task, pack)
            if step.managed_capabilities and (
                step.managed_capabilities.tools or step.managed_capabilities.skills
            ):
                if self.capabilities is None:
                    raise RuntimeError("Managed method capabilities are not configured")
                if await self.capabilities(repo).hold_method(
                    str(task["owner_actor_id"]), str(task["session_id"])
                ):
                    return TaskState.WAITING
            attempts = dispatch_attempts(await repo.list_attempts(task_id))
            question = task["original_input"].get("input", {})
            planner = None
            if htn.active(task):
                saved = await repo.latest_task_payload(task_id, htn.EVENT)
                planner = htn.HierarchicalPlanner(task, saved)
                if planner.stale_edit:
                    settled = planner.advance(
                        {"action": "clarify", "reason": "stale_edit"}
                    )
                    async with repo.transaction():
                        fresh_task = await repo.get_task(task_id, for_update=True)
                        if fresh_task["state"] not in (
                            TaskState.QUEUED,
                            TaskState.RUNNING,
                        ):
                            return fresh_task["state"]
                        if fresh_task["state"] == TaskState.QUEUED:
                            fresh_task = await led.transition(
                                task_id, TaskState.RUNNING
                            )
                        art = await repo.put_artifact(
                            task_id=task_id,
                            attempt_id=None,
                            name=step.output_artifact,
                            kind="step",
                            content=settled,
                        )
                        await repo.cas_task(
                            task_id,
                            expected_version=int(fresh_task["state_version"]),
                            current_step=int(fresh_task["current_step"]) + 1,
                        )
                        await repo.append_event(
                            session_id=str(fresh_task["session_id"]),
                            kind="task",
                            event_type="step/accepted",
                            payload={
                                "step_id": step.step_id,
                                "artifact": art,
                                "checks": [],
                                "consumed": "0",
                                "short_circuit": "stale_edit",
                            },
                            task_id=task_id,
                            attempt_id=None,
                        )
                        await self._requeue(led, task_id)
                    await repo.commit()
                    return TaskState.QUEUED
                # An intermediate decision settles its own model turn. Only a
                # rejection since that decision belongs to the current repair.
                if saved:
                    attempts_for_repair = [
                        a
                        for a in attempts
                        if (a.get("refs") or {}).get("planning_turn") == planner.turns
                    ]
                else:
                    attempts_for_repair = attempts
                question = planner.prompt()
            else:
                attempts_for_repair = attempts
            reworks = sum(
                1
                for a in attempts_for_repair
                if a["step_id"] == step.step_id
                and a["status"] == AttemptState.FAILED
                and a["failure_code"] == "acceptance"
            )
            timeout = STEP_TIMEOUT_SECONDS
            if task["profile_id"] == FIND_EXPERT.profile_id and str(
                task.get("profile_version")
            ) in {"6", "7"}:
                remaining = 150.0
                if (reworks or (planner and attempts)) and str(
                    task["profile_version"]
                ) == "7":
                    elapsed = (
                        datetime.now(UTC) - attempts[0]["created_at"]
                    ).total_seconds()
                    remaining -= max(0, elapsed)
                    min_turn = htn.MIN_HTN_TURN_SECONDS if planner else 1e-9
                    if remaining < min_turn:
                        return (
                            await led.transition(
                                task_id,
                                TaskState.FAILED,
                                reason={"code": "selection_planning_timeout"},
                            )
                        )["state"]
                timeout = min(timeout, remaining) if timeout is not None else remaining
            elif planner is not None and task["profile_id"] == INCUBATE.profile_id:
                inc_timeout = float(
                    ((task.get("original_input") or {}).get("input") or {})
                    .get("incubation", {})
                    .get("timeout_seconds")
                    or (STEP_TIMEOUT_SECONDS or 300.0)
                )
                if attempts:
                    elapsed = (
                        datetime.now(UTC) - attempts[0]["created_at"]
                    ).total_seconds()
                    remaining_inc = inc_timeout - max(0.0, elapsed)
                    if remaining_inc < htn.MIN_HTN_TURN_SECONDS:
                        return (
                            await led.transition(
                                task_id,
                                TaskState.FAILED,
                                reason={"code": "selection_planning_timeout"},
                            )
                        )["state"]
                    timeout = (
                        min(timeout, remaining_inc)
                        if timeout is not None
                        else remaining_inc
                    )
            inputs = {}
            for name in () if view.planned else step.input_refs:
                art = await repo.get_artifact(task_id=task_id, name=name)
                if art is None:
                    return (
                        await led.transition(
                            task_id,
                            TaskState.FAILED,
                            reason={
                                "code": "missing_input",
                                "step": step.step_id,
                                "artifact": name,
                            },
                        )
                    )["state"]
                inputs[name] = {"version": art["version"], "content": art["content"]}
            try:
                if view.planned:
                    try:
                        opened = await led.open_method_step(
                            task_id,
                            expected_version=task["state_version"],
                            planning_turn=planner.turns if planner else None,
                        )
                    except MethodPlanInvalid as exc:
                        if view.planned_by_model:
                            raise
                        # 固定专家：前面的成果对不上，和旧路「缺输入」一样停下（SDD 0050）
                        return (
                            await led.transition(
                                task_id,
                                TaskState.FAILED,
                                reason={
                                    "code": "missing_input",
                                    "step": step.step_id,
                                    "detail": str(exc),
                                },
                            )
                        )["state"]
                    step, inputs, view = (
                        opened["step"],
                        opened["inputs"],
                        opened["execution"],
                    )
                    pack = view.pack
                else:
                    opened = await led.open_attempt(
                        task_id,
                        human_role=step.human_role,
                        ai_role=ROLES[step.ai_role],
                        step_id=step.step_id,
                        step_version=step.step_version,
                        input_artifact_versions=[
                            {"name": k, "version": v["version"]}
                            for k, v in inputs.items()
                        ],
                        reserve=Decimal(step.reserve),
                        meta={
                            "reworks": reworks,
                            **({"planning_turn": planner.turns} if planner else {}),
                        },
                    )
            except BudgetExhausted as exc:
                log.info("budget exhausted before step %s: %s", step.step_id, exc)
                return await self._hard_stop(led, repo, task_id)
            bound_step = step
            if planner is not None:
                # Bind the durable step first. The planner owns the turn's response
                # contract even when an author-order plan supplied that step.
                rules, schema = planner.model_contract(question)
                step = step.model_copy(
                    update={
                        "method_text": rules,
                        "output_schema": schema,
                        "acceptance": (AcceptanceRule(kind="json_object"),),
                    }
                )
            attempt_id = opened["attempt_id"]
            await repo.append_event(
                session_id=str(task["session_id"]),
                kind="task",
                event_type="step/started",
                payload={
                    "step_id": step.step_id,
                    "title": step.title,
                    "attempt_id": attempt_id,
                    "rework": reworks,
                },
                task_id=task_id,
                attempt_id=attempt_id,
            )
            await repo.commit()
            thread_id = task["thread_id"]
            if (
                task["profile_id"] == FIND_EXPERT.profile_id
                and str(task.get("profile_version")) == "5"
            ):
                from app.application.workbench.formal_expert_intake import snapshot

                question = {**question, "directory": await snapshot(repo, task)}
            # 本步之前用户答过的：开步前的问题（ask_before）、停下时附的要求、模型问过的
            answered = await self._answers_for_step(repo, task, step)
            if step.ask_before and answered["ask_before"] is None:
                # 工作台发起的澄清：开步前一次问完（approval.md「Task 级：澄清·工作台发起」）
                await led.attempt_transition(
                    attempt_id, AttemptState.CANCELLED, failure_code="ask_before"
                )
                await repo.commit()
                it = await led.open_interaction(
                    task_id,
                    kind="question",
                    prompt=InteractionPrompt(
                        title=f"开始「{step.title}」之前，专家想先问你",
                        question=step.ask_before[0].question
                        if len(step.ask_before) == 1
                        else f"{len(step.ask_before)} 个问题",
                        options=[],
                        subject={
                            "step_id": step.step_id,
                            "ask_before": True,
                            "questions": [
                                {
                                    "id": q.id,
                                    "header": "",
                                    "question": q.question,
                                    "options": [
                                        {
                                            "label": o.get("label", ""),
                                            "description": "",
                                            "id": o.get("id", ""),
                                        }
                                        for o in q.options
                                    ],
                                    "is_other": q.allow_other,
                                    "is_secret": False,
                                }
                                for q in step.ask_before
                            ],
                        },
                    ),
                    waiting_reason=WaitingReason.INPUT,
                )
                log.info(
                    "step %s asks before start interaction=%s",
                    step.step_id,
                    it["interaction_id"],
                )
                return TaskState.WAITING
            # 受理关口（账 130）：第一步先判问题归不归这位专家。做过一步的、用户说了照做的，不再判
            intake = (
                pack.intake_scope()
                if step.step_id == pack.workflow[0].step_id
                and not answered["proceed"]
                and not any(
                    a["status"] == AttemptState.COMPLETED
                    and a["step_id"] in {st.step_id for st in pack.workflow}
                    for a in attempts
                )
                else None
            )
            # 这一次委托的底稿放在自己那一格，不覆盖别的对话与前几次（所有者 2026-10-14）
            folder = task_folder(task, pack.name or pack.title)
            # 重做：把上一次没过的各条告诉专家（所有者 2026-10-17 定），不然它不知道该改哪里
            rejected = (
                [
                    e["payload"]
                    for e in await repo.list_task_events(
                        task_id, types=("step/rejected",)
                    )
                    if e["payload"].get("step_id") == step.step_id
                ]
                if reworks
                else []
            )
            # 孵化方法（专家孵化方案第八节）：模型只看契约列死的材料（0029 第 6.4 节），
            # 不加用户的记忆、不给读项目记录的说明
            sealed = pack.profile_id in SEALED_INPUT
            text = self.compose(
                step,
                question,
                inputs,
                reworks,
                rework_failures=rejected[-1].get("failures") if rejected else None,
                sealed_planning=planner is not None,
                folder=folder,
                records_task=task_id if self.records and not sealed else None,
                tool_task=task_id if self.records else None,
                listed_data_task=(
                    task_id
                    if self.records
                    and task.get("pack_source") in SNAPSHOT_SOURCES
                    and knowbots.EXPERT_DATA_TOOLS & set(step.tools)
                    else None
                ),
                ask_before_answers=answered["ask_before"],
                change_request=answered["change_request"],
                user_facts=None
                if sealed
                else memory_note(
                    await repo.list_memories(
                        str(task["owner_actor_id"]), enabled_only=True
                    )
                ),
                last_step=pack.workflow[-1].step_id == step.step_id,
                intake=intake,
            )

        result = await self.driver.run_turn(thread_id, text, timeout=timeout)

        try:
            assessment = await self._assess_step(
                task_id, attempt_id, step, result, folder, intake
            )
        except Exception as exc:  # The completed turn still needs cost settlement.
            log.exception(
                "step assessment failed task=%s attempt=%s", task_id, attempt_id
            )
            assessment = StepAssessment(error=type(exc).__name__)
        return await self._settle_step(
            task_id, attempt_id, view, bound_step, result, assessment, reworks, intake
        )

    async def _assess_step(
        self,
        task_id: str,
        attempt_id: str,
        step: StepContract,
        result: TurnResult,
        folder: str,
        intake: Scope | None,
    ) -> StepAssessment:
        """Read evidence without a task lock; settlement rechecks the active binding."""
        async with self.stores() as repo:
            await Ledger(repo).end_turn_waits(task_id, attempt_id=attempt_id)
            task = await repo.get_task(task_id)
            attempt = await repo.get_attempt(attempt_id)
            if attempt["status"] in ATTEMPT_TERMINAL or (attempt.get("refs") or {}).get(
                "permission_revocation"
            ):
                return StepAssessment()
            if (
                result.stopped_by_user
                or result.file_retry_blocked
                or result.lookup_failure
                or result.lookup_stop_unconfirmed
                or result.environment_lost
                or ((result.error or result.interrupted) and not result.timed_out)
                or (intake and out_of_scope(result.final_text))
            ):
                return StepAssessment()
            verdict = (
                timed_out(
                    int(STEP_TIMEOUT_SECONDS // 60)
                    if STEP_TIMEOUT_SECONDS is not None
                    else None,
                    step.acceptance,
                )
                if result.timed_out
                else await judge_numbers(
                    judge(
                        result.final_text,
                        step.acceptance,
                        output_shape=step.output_schema if is_dynamic(task) else None,
                    ),
                    step.acceptance,
                    repo=repo,
                    task=task,
                    reader=self.reader,
                )
            )
            profile = (task["profile_id"], str(task.get("profile_version")))
            selecting = profile in {("INCUBATE", "2"), ("FIND_EXPERT", "7")}
            planning = None
            if not verdict.ok and htn.active(task) and not result.timed_out:
                formatted = htn.recover_decision(result.final_text)
                if formatted is not None:
                    verdict.ok = True
                    verdict.parsed = formatted
                    verdict.failures.clear()
            if verdict.ok and htn.active(task):
                try:
                    planner = htn.HierarchicalPlanner(
                        task, await repo.latest_task_payload(task_id, htn.EVENT)
                    )
                    planner.turns = (
                        len(dispatch_attempts(await repo.list_attempts(task_id))) - 1
                    )
                    final = planner.advance(verdict.parsed, require_choice_check=True)
                    if final is None:
                        planning = planner.snapshot()
                    else:
                        verdict.parsed = final
                except (ValueError, KeyError) as exc:
                    verdict.ok = False
                    detail = str(exc)
                    if isinstance(exc, ValidationError):
                        detail = ", ".join(
                            f"{'.'.join(map(str, issue['loc']))}: {issue['msg']}"
                            for issue in exc.errors(
                                include_input=False, include_url=False
                            )
                        )
                    verdict.failures.append(
                        "planning: " + detail[:REWORK_FAILURE_CHARS]
                    )
            if htn.active(task) and not verdict.ok and not result.timed_out:
                attempts_used = len(
                    dispatch_attempts(await repo.list_attempts(task_id))
                )
                current_planner = htn.HierarchicalPlanner(
                    task, await repo.latest_task_payload(task_id, htn.EVENT)
                )
                if attempts_used >= current_planner.max_calls:
                    verdict.parsed = current_planner.unresolved(
                        current_planner.current,
                        "gap",
                        "规划已达调用次数上限，仍未取得可验证的步骤。",
                    )
                    verdict.ok = True
                    verdict.failures.clear()
            if (
                verdict.ok
                and planning is None
                and (
                    selecting
                    or (profile[0] == "FIND_EXPERT" and profile[1] in {"5", "6"})
                )
            ):
                detail = ""
                rule = "selection" if selecting else "expert_match"
                try:
                    if profile == ("INCUBATE", "2"):
                        from app.domain.workbench.incubations import read_handback

                        context = task["original_input"]["input"]["incubation"][
                            "selection_context"
                        ]
                        read_handback(verdict.parsed, context)
                    elif profile == ("FIND_EXPERT", "7"):
                        from app.domain.workbench.temporary_plan import read_choice

                        read_choice(task, verdict.parsed, check_graph=True)
                    elif str(task["profile_version"]) == "6":
                        from app.domain.workbench.formal_method_generated import (
                            MethodRef,
                        )
                        from app.domain.workbench.temporary_plan import Choice

                        proposal = Choice.model_validate(verdict.parsed)
                        entries = task["original_input"]["input"]["catalog"]["entries"]
                        if any(
                            ref
                            not in [
                                MethodRef.model_validate(e["reference"])
                                for e in entries
                            ]
                            for ref in proposal.steps
                        ):
                            raise ValueError(
                                "The planner selected a method outside the approved catalog"
                            )
                    elif str(task["profile_version"]) == "5":
                        from app.application.workbench.formal_expert_intake import (
                            snapshot,
                        )
                        from app.domain.workbench.formal_expert_match import (
                            assess_proposal,
                        )

                        verdict.parsed = assess_proposal(
                            task["original_input"]["input"]["text"],
                            await snapshot(repo, task),
                            verdict.parsed,
                        ).model_dump(mode="json")
                    else:
                        raise ValueError("Retired expert matching contract")
                except (ValueError, KeyError) as exc:
                    if selecting and isinstance(exc, ValidationError):
                        problems = exc.errors(include_input=False, include_url=False)
                        detail = "; ".join(
                            f"{'.'.join(map(str, p['loc']))}: {p['msg']}"
                            for p in problems[:3]
                        )[:REWORK_FAILURE_CHARS]
                    else:
                        detail = str(exc)[:REWORK_FAILURE_CHARS]
                    verdict.ok = False
                    verdict.failures.append(rule + ": " + detail)
                verdict.checks.append(
                    {
                        "rule": rule,
                        "pass": not detail,
                        "detail": detail,
                        "label": "草图符合本轮目录及编排规则"
                        if selecting
                        else "匹配依据与原问题、目录声明一致",
                        "message": (
                            "草图未通过核验" if selecting else "匹配依据未通过核验"
                        )
                        if detail
                        else "",
                    }
                )
            # 成稿文件写了没有：先认这一轮报过的 fileChange；没见到就经会合点问代理那个文件在不在
            # （0022 段 4）：在 → 认；明确不在 → 验收不过；问不到 → 只记事件、不填路径（软检查）
            written = None
            checked = None
            output_file = placed(step.output_file, folder) if step.output_file else None
            if verdict.ok and output_file:
                seen = deliverable_seen(result.files, output_file)
                found = None
                if not seen and self.deliverables is not None:
                    session = await repo.get_session(str(task["session_id"]))
                    found = await self.deliverables.exists(
                        owner=str(task["owner_actor_id"]),
                        directory=session.get("project_root"),
                        path=output_file,
                    )
                verdict, written, checked = harden(
                    verdict, written=seen, found=found, output_file=output_file
                )
            workspace_sha256 = None
            if verdict.ok and written and output_file:
                fingerprints = await self._fingerprints(repo, task, [output_file])
                workspace_sha256 = fingerprints[output_file]
            return StepAssessment(
                verdict,
                output_file,
                written,
                checked,
                planning=planning,
                workspace_sha256=workspace_sha256,
            )

    async def _settle_step(
        self,
        task_id: str,
        attempt_id: str,
        view: ExecutionPlan,
        step: StepContract,
        result: TurnResult,
        assessment: StepAssessment,
        reworks: int,
        intake: Scope | None,
    ) -> str:
        """All outcome writes, accounting and cursor changes commit together."""
        pack = view.pack
        async with self.stores() as repo, repo.transaction():
            await repo.get_task(task_id, for_update=True)
            led = Ledger(repo)
            consumed = result.cost or Decimal("0")
            cost_known = result.not_started or (
                result.usage_final and result.cost is not None
            )
            # 这一轮结束了：它里面还挂着的问题作废、委托回到在跑，下面才按结果走得下去
            await led.end_turn_waits(task_id, attempt_id=attempt_id)
            task = await repo.get_task(task_id)
            attempt = await repo.get_attempt(attempt_id)
            if (
                str(attempt["task_id"]) != task_id
                or attempt["step_id"] != step.step_id
                or attempt["step_version"] != step.step_version
            ):
                raise MethodPlanInvalid(
                    "step result does not belong to this task instance"
                )
            settled = attempt["status"] in ATTEMPT_TERMINAL
            revoked = bool((attempt.get("refs") or {}).get("permission_revocation"))
            if revoked and not cost_known and not settled:
                refs = {
                    **(attempt.get("refs") or {}),
                    "usage_observed": {
                        "turn_id": result.turn_id,
                        "tokens": result.tokens,
                        "estimated_cost": str(result.cost)
                        if result.cost is not None
                        else None,
                        "complete": False,
                    },
                }
                if result.turn_id:
                    refs["runtime_turn_id"] = result.turn_id
                await repo.update_attempt(attempt_id, refs=refs)
            if not settled and attempt["status"] in (
                AttemptState.CREATED,
                AttemptState.SUSPENDED,
            ):
                await led.attempt_transition(attempt_id, AttemptState.RUNNING)
            if settled:
                # 这一轮跑着的时候委托已被别人收尾（取消、测试超时、对账；0034 §三.1），尝试也已关掉：
                # 花掉的钱补记到委托上（按这一轮的编号只记一次）；这一轮结束了，放开项目，安静停下
                if (
                    (attempt.get("refs") or {}).get("usage_pending")
                    and not cost_known
                    and result.turn_id
                ):
                    await led.observe_pending_usage(
                        task_id,
                        attempt_id=attempt_id,
                        turn_id=result.turn_id,
                        estimated_cost=result.cost,
                        tokens=result.tokens,
                    )
                if cost_known or (
                    result.cost is not None
                    and not (attempt.get("refs") or {}).get("usage_pending")
                ):
                    await led.record_late_cost(
                        task_id,
                        attempt_id=attempt_id,
                        consumed=consumed,
                        tokens=result.tokens,
                        turn_id=result.turn_id,
                        not_started=result.not_started,
                    )
                if (
                    not revoked
                    or result.not_started
                    or result.permission_failure
                    or (result.interrupted and not result.permission_stop_unconfirmed)
                ):
                    await led.release_turn(task_id, attempt_id=attempt_id)
                return (await repo.get_task(task_id))["state"]
            task = await repo.get_task(task_id)
            if str(task.get("active_attempt_id")) != attempt_id:
                raise MethodPlanInvalid("step result is no longer the active attempt")
            if task["cancel_requested_at"] is not None:
                # 用户点了停止：这一步被中断。已经花的照记，做完的部分交回
                await led.attempt_transition(
                    attempt_id,
                    AttemptState.CANCELLED,
                    consumed=consumed if cost_known else Decimal("0"),
                    tokens=result.tokens,
                    turn_id=result.turn_id,
                    failure_code="cancelled",
                    usage_pending=not cost_known,
                    pending_cost=result.cost if not cost_known else None,
                )
                if task["state"] in TASK_TERMINAL:
                    # 停在等人批准、等人回答时取消的：委托已经收成「已取消」，这里只把这一步记完
                    return task["state"]
                return (
                    await led.transition(
                        task_id, TaskState.CANCELLED, reason={"by": "user"}
                    )
                )["state"]
            if (
                result.lookup_stop_unconfirmed
                or result.tool_stop_unconfirmed
                or result.idle_stop_unconfirmed
                or result.permission_stop_unconfirmed
                or (
                    (attempt.get("refs") or {}).get("permission_revocation")
                    and (result.error or result.environment_lost or result.timed_out)
                    and not (
                        result.permission_failure
                        or result.interrupted
                        or result.not_started
                    )
                )
            ):
                await led.settle_unattended(
                    task_id,
                    expected_version=int(task["state_version"]),
                    reason={
                        "error": result.error,
                        "code": "method_permission_stop_unconfirmed"
                        if (attempt.get("refs") or {}).get("permission_revocation")
                        else "step_progress_stop_unconfirmed"
                        if result.idle_stop_unconfirmed
                        else "tool_execution_stop_unconfirmed"
                        if result.tool_stop_unconfirmed
                        else "expert_lookup_stop_unconfirmed",
                    },
                    stopped=False,
                    observed=result,
                )
                return (await repo.get_task(task_id))["state"]
            if revoked:
                from app.application.workbench.method_permission_recovery import (
                    hold_revoked_method,
                )

                await led.attempt_transition(
                    attempt_id,
                    AttemptState.FAILED,
                    consumed=consumed if cost_known else Decimal("0"),
                    tokens=result.tokens,
                    turn_id=result.turn_id,
                    failure_code="method_permission_revoked",
                    retryable=True,
                    usage_pending=not cost_known,
                    pending_cost=result.cost if not cost_known else None,
                )
                return await hold_revoked_method(
                    repo,
                    task,
                    attempt,
                    cost_unknown=not cost_known,
                )
            if result.file_retry_blocked:
                return await led.hold_file_retry(task, attempt_id, result)
            if (
                result.cost is None
                and not result.not_started
                and (result.turn_id or result.usage_known)
                and not result.stopped_by_user
            ):
                return await led.hold_unpriced_turn(task, attempt_id, result)
            if result.idle_failure:
                await led.attempt_transition(
                    attempt_id,
                    AttemptState.FAILED,
                    consumed=consumed,
                    tokens=result.tokens,
                    turn_id=result.turn_id,
                    failure_code="step_progress",
                    retryable=True,
                )
                note = (
                    STEP_STOP_REASONS[result.idle_failure]
                    + "本轮费用已记录；由你决定重做或停止，不会自动重试或追加预算。"
                )
                await repo.append_event(
                    session_id=str(task["session_id"]),
                    kind="task",
                    event_type="step/stopped",
                    payload={
                        "step_id": step.step_id,
                        "note": note,
                        "by": "progress_guard",
                        "reason": result.idle_failure,
                    },
                    task_id=task_id,
                    attempt_id=attempt_id,
                )
                await led.open_interaction(
                    task_id,
                    kind="input",
                    prompt=InteractionPrompt(
                        title=f"第「{step.title}」步已暂停",
                        question=note,
                        options=[
                            {"id": "rework", "label": "重做这一步"},
                            {"id": "stop", "label": "停止"},
                        ],
                        subject={
                            "step_id": step.step_id,
                            "stopped": True,
                            "note": note,
                            "last_output": (result.final_text or "")[:2000],
                        },
                    ),
                    waiting_reason=WaitingReason.INPUT,
                    attempt_id=attempt_id,
                )
                return TaskState.WAITING
            if result.lookup_failure:
                if (
                    task["profile_id"] == INCUBATE.profile_id
                    and result.lookup_failure == "budget_limit"
                ):
                    await led.attempt_transition(
                        attempt_id,
                        AttemptState.BUDGET_EXCEEDED,
                        consumed=consumed,
                        tokens=result.tokens,
                        turn_id=result.turn_id,
                    )
                    return TaskState.WAITING
                await led.attempt_transition(
                    attempt_id,
                    AttemptState.FAILED,
                    consumed=consumed,
                    tokens=result.tokens,
                    turn_id=result.turn_id,
                    failure_code=PLATFORM_FAILURE,
                    retryable=False,
                )
                return (
                    await led.transition(
                        task_id,
                        TaskState.FAILED,
                        reason={
                            "code": "expert_lookup_failed",
                            "error": result.lookup_failure,
                            "message": LOOKUP_STOP_REASONS[result.lookup_failure],
                        },
                    )
                )["state"]
            check_error = assessment.error
            if not check_error and view.planned:
                try:
                    current = await execution_for_task(repo, task)
                    if (
                        current is None
                        or current.receipt != view.receipt
                        or await active_method_step(repo, task, current) != step
                    ):
                        raise MethodPlanInvalid(
                            "step result belongs to a stale plan or instance"
                        )
                except MethodPlanInvalid as exc:
                    check_error = type(exc).__name__
            if check_error:
                await led.attempt_transition(
                    attempt_id,
                    AttemptState.FAILED,
                    consumed=consumed,
                    tokens=result.tokens,
                    turn_id=result.turn_id,
                    failure_code=PLATFORM_FAILURE,
                    retryable=False,
                )
                return (
                    await led.transition(
                        task_id,
                        TaskState.FAILED,
                        reason={
                            "error": "step assessment failed",
                            "type": check_error,
                            "platform": True,
                        },
                    )
                )["state"]
            if result.stopped_by_user:
                # 停下以后保留用户原说明。仅在上次费用已核清时提供重做。
                await led.attempt_transition(
                    attempt_id,
                    AttemptState.FAILED,
                    consumed=consumed if cost_known else Decimal("0"),
                    tokens=result.tokens,
                    turn_id=result.turn_id,
                    failure_code="stopped",
                    retryable=cost_known,
                    usage_pending=not cost_known,
                    pending_cost=None if cost_known else result.cost,
                )
                await repo.append_event(
                    session_id=str(task["session_id"]),
                    kind="task",
                    event_type="step/stopped",
                    payload={
                        "step_id": step.step_id,
                        "note": result.stop_note,
                        "by": "user",
                    },
                    task_id=task_id,
                    attempt_id=attempt_id,
                )
                it = await led.open_interaction(
                    task_id,
                    kind="input",
                    prompt=InteractionPrompt(
                        title=f"你停下了第「{step.title}」步",
                        question="本轮费用待核对，已保留原占用。可停止委托，请勿重做。"
                        if not cost_known
                        else "带着你的要求重做这一步，还是停止？"
                        if result.stop_note
                        else "重做这一步，还是停止？",
                        options=[
                            *(
                                [{"id": "rework", "label": "重做这一步"}]
                                if cost_known
                                else []
                            ),
                            {"id": "stop", "label": "停止"},
                        ],
                        subject={
                            "step_id": step.step_id,
                            "stopped": True,
                            **(
                                {"block_code": "model_cost_unverified"}
                                if not cost_known
                                else {}
                            ),
                            "note": result.stop_note,
                            "last_output": (result.final_text or "")[:2000],
                        },
                    ),
                    waiting_reason=WaitingReason.INPUT,
                    attempt_id=attempt_id,
                )
                log.info(
                    "step %s stopped by user interaction=%s",
                    step.step_id,
                    it["interaction_id"],
                )
                return TaskState.WAITING
            if result.environment_lost or (
                (result.error or result.interrupted) and not result.timed_out
            ):
                await led.attempt_transition(
                    attempt_id,
                    AttemptState.FAILED,
                    consumed=consumed,
                    tokens=result.tokens,
                    turn_id=result.turn_id,
                    failure_code="environment"
                    if result.environment_lost
                    else PLATFORM_FAILURE
                    if result.platform_failure
                    else "turn_error",
                    retryable=True,
                )
                reason = WaitingReason.ENVIRONMENT if result.environment_lost else None
                if reason:
                    return (
                        await led.transition(
                            task_id,
                            TaskState.WAITING,
                            waiting_reason=reason,
                            reason={"error": result.error},
                        )
                    )["state"]
                return (
                    await led.transition(
                        task_id,
                        TaskState.FAILED,
                        reason={
                            "error": result.error,
                            "platform": result.platform_failure,
                        },
                    )
                )["state"]
            declined = out_of_scope(result.final_text) if intake else None
            if declined is not None:
                return await self._out_of_scope(
                    led, repo, task, pack, step, attempt_id, result, declined
                )
            budget = task["budget"]
            # 用户给了上限才有「超了」这回事。不给上限的，花多少记多少，停不停由用户看着定
            limit = budget.get("limit")
            if limit is not None and consumed > Decimal(str(limit)) - Decimal(
                str(budget["used"])
            ):
                await led.attempt_transition(
                    attempt_id,
                    AttemptState.BUDGET_EXCEEDED,
                    consumed=consumed,
                    tokens=result.tokens,
                    turn_id=result.turn_id,
                )
                return TaskState.WAITING
            verdict = assessment.verdict
            assert verdict is not None
            output_file, written, checked = (
                assessment.output_file,
                assessment.written,
                assessment.checked,
            )
            if checked is not None:
                await repo.append_event(
                    session_id=str(task["session_id"]),
                    kind="task",
                    event_type="step/deliverable",
                    payload={
                        "step_id": step.step_id,
                        "path": output_file,
                        "seen": written,
                        "checked": checked,
                    },
                    task_id=task_id,
                    attempt_id=attempt_id,
                )
            if verdict.ok and assessment.planning is not None:
                await led.attempt_transition(
                    attempt_id,
                    AttemptState.COMPLETED,
                    consumed=consumed,
                    tokens=result.tokens,
                    turn_id=result.turn_id,
                )
                await repo.append_event(
                    session_id=str(task["session_id"]),
                    task_id=task_id,
                    attempt_id=attempt_id,
                    kind="task",
                    event_type=htn.EVENT,
                    payload=assessment.planning,
                )
                await self._requeue(led, task_id)
                return TaskState.QUEUED
            if verdict.ok:
                art = await repo.put_artifact(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    name=step.output_artifact,
                    kind="step",
                    content=verdict.parsed,
                    workspace_path=output_file if written else None,
                    workspace_sha256=assessment.workspace_sha256,
                )
                await led.attempt_transition(
                    attempt_id,
                    AttemptState.COMPLETED,
                    consumed=consumed,
                    tokens=result.tokens,
                    turn_id=result.turn_id,
                    output_artifacts=[
                        {
                            "name": art["name"],
                            "version": art["version"],
                            "id": art["id"],
                        }
                    ],
                )
                task = await repo.get_task(task_id)
                await repo.cas_task(
                    task_id,
                    expected_version=int(task["state_version"]),
                    current_step=int(task["current_step"]) + 1,
                )
                await repo.append_event(
                    session_id=str(task["session_id"]),
                    kind="task",
                    event_type="step/accepted",
                    payload={
                        "step_id": step.step_id,
                        "artifact": art,
                        "checks": verdict.checks,
                        "consumed": str(consumed),
                    },
                    task_id=task_id,
                    attempt_id=attempt_id,
                )
                await self._requeue(led, task_id)
                return TaskState.QUEUED
            # 不合格
            await led.attempt_transition(
                attempt_id,
                AttemptState.FAILED,
                consumed=consumed,
                tokens=result.tokens,
                turn_id=result.turn_id,
                # 超时也记成验收不过：返工额度照算，不会因为一直超时而无限重做
                failure_code="acceptance",
                retryable=True,
            )
            await repo.append_event(
                session_id=str(task["session_id"]),
                kind="task",
                event_type="step/rejected",
                payload={
                    "step_id": step.step_id,
                    "failures": verdict.failures,
                    "checks": verdict.checks,
                    "rework": reworks,
                    "on_reject": step.on_reject,
                    # 没通过的这一次交回了什么，留着：重做之后还看得到（AT-INV-21）
                    "returned": {
                        "content": verdict.parsed,
                        "raw": None
                        if verdict.parsed is not None
                        else (result.final_text or "")[:RAW_CHARS],
                    },
                },
                task_id=task_id,
                attempt_id=attempt_id,
            )
            if reworks < step.max_reworks:  # 还有返工额度：重做本步
                await self._requeue(led, task_id)
                return TaskState.QUEUED
            if (
                task["profile_id"] == "FIND_EXPERT"
                and str(task.get("profile_version")) == "7"
            ):
                return (
                    await led.transition(
                        task_id,
                        TaskState.FAILED,
                        reason={
                            "code": "selection_repair_failed",
                            "failures": verdict.failures,
                        },
                    )
                )["state"]
            backs = 0
            if step.on_reject == "back" and step.back_to:  # 回到指定的前一步
                backs = sum(
                    1
                    for e in await repo.list_task_events(
                        task_id, types=("step/went_back",)
                    )
                    if e["payload"].get("step_id") == step.step_id
                )
                if backs < step.max_backs:
                    task = await repo.get_task(task_id)
                    await repo.append_event(
                        session_id=str(task["session_id"]),
                        kind="task",
                        event_type="step/went_back",
                        payload={
                            "step_id": step.step_id,
                            "back_to": step.back_to,
                            "time": backs + 1,
                            "of": step.max_backs,
                        },
                        task_id=task_id,
                        attempt_id=attempt_id,
                    )
                    await repo.cas_task(
                        task_id,
                        expected_version=int(task["state_version"]),
                        current_step=pack.index_of(step.back_to),
                    )
                    await self._requeue(led, task_id)
                    return TaskState.QUEUED
            # 返工用尽、退回的次数也用尽：交人（AT-24）
            it = await led.open_interaction(
                task_id,
                kind="input",
                prompt=InteractionPrompt(
                    title=f"第「{step.title}」步没有通过验收",
                    question=(
                        f"这一步已经退回前面重做过 {backs} 次，回来仍然没有通过。"
                        "要再试一次，还是停止？"
                        if backs
                        else "要再试一次，还是停止？"
                    ),
                    options=[
                        {"id": "rework", "label": "再试一次"},
                        {"id": "stop", "label": "停止"},
                    ],
                    subject={
                        "step_id": step.step_id,
                        "failures": verdict.failures,
                        "last_output": (result.final_text or "")[:2000],
                        "backs": backs,
                    },
                    unknowns=verdict.failures,
                ),
                waiting_reason=WaitingReason.INPUT,
                attempt_id=attempt_id,
            )
            log.info(
                "step %s handed to human interaction=%s",
                step.step_id,
                it["interaction_id"],
            )
            return TaskState.WAITING

    async def _plan_data(self, task_id: str) -> str:
        """第 0 步「定数据」（decisions ⑭）：模型读专家的做法和用户的问题，用「查主体」
        「提出数据」两个工具提这件委托要哪些数据。不验收、不进游标；提了就停在步骤之间
        等用户确认（确认时能换、改、去掉、加），没提就接着第 1 步。"""
        async with self.stores() as repo:
            led = Ledger(repo)
            task = await repo.get_task(task_id)
            view = await execution_for_task(repo, task)
            assert view is not None
            pack = view.pack
            if not self.records:
                if view.planned_by_model:
                    return (
                        await led.transition(
                            task_id,
                            TaskState.FAILED,
                            reason={
                                "code": "mcp_unavailable",
                                "message": "工作台数据工具不可用，不能跳过数据确认",
                            },
                        )
                    )["state"]
                # 沙箱里没配工作台的工具：提不了，照现有的做
                async with repo.transaction():
                    await repo.update_task_resolution(task_id, status="ready")
                await repo.commit()
                return TaskState.QUEUED
            data_step = StepContract(
                human_role="not_required",
                ai_role="planner",
                step_id=DATA_STEP_ID,
                title=DATA_STEP_TITLE,
                method_text="Propose authorized data needs",
                output_artifact=DATA_STEP_ID,
            )
            try:
                opened = await led.open_attempt(
                    task_id,
                    step_id=DATA_STEP_ID,
                    human_role=data_step.human_role,
                    ai_role=ROLES[data_step.ai_role],
                    step_version="1",
                    input_artifact_versions=[],
                    reserve=DATA_STEP_RESERVE,
                    meta={"data_step": True},
                )
            except BudgetExhausted as exc:
                log.info("budget exhausted before the data step: %s", exc)
                return await self._hard_stop(led, repo, task_id)
            attempt_id = opened["attempt_id"]
            await repo.append_event(
                session_id=str(task["session_id"]),
                kind="task",
                event_type="step/started",
                payload={
                    "step_id": DATA_STEP_ID,
                    "title": DATA_STEP_TITLE,
                    "attempt_id": attempt_id,
                    "rework": 0,
                },
                task_id=task_id,
                attempt_id=attempt_id,
            )
            await repo.commit()
            bound = sum(
                1
                for p in await repo.list_task_data(task_id)
                if p.get("basis") == "frozen_binding"
            )
            answered = await self._answers_for_step(repo, task, data_step)
            text = compose_data_plan(
                pack,
                task["original_input"].get("input", {}),
                task_id,
                bound,
                scope_change=answered["change_request"]
                if answered["proceed"]
                else None,
            )
            thread_id = task["thread_id"]

        result = await self.driver.run_turn(
            thread_id, text, timeout=STEP_TIMEOUT_SECONDS
        )

        async with self.stores() as repo, repo.transaction():
            # DataWaiter also locks resolution before task; keep one lock order.
            await repo.get_task_resolution(task_id, for_update=True)
            await repo.get_task(task_id, for_update=True)
            led = Ledger(repo)
            consumed = result.cost or Decimal("0")
            await led.end_turn_waits(task_id, attempt_id=attempt_id)
            attempt = await repo.get_attempt(attempt_id)
            status = attempt["status"]
            known = result.not_started or (
                result.usage_final and result.cost is not None
            )
            if status in (AttemptState.CREATED, AttemptState.SUSPENDED):
                await led.attempt_transition(attempt_id, AttemptState.RUNNING)
            if status in ATTEMPT_TERMINAL:
                if (attempt.get("refs") or {}).get("usage_pending") and not known:
                    if result.turn_id:
                        await led.observe_pending_usage(
                            task_id,
                            attempt_id=attempt_id,
                            turn_id=result.turn_id,
                            estimated_cost=result.cost,
                            tokens=result.tokens,
                        )
                elif known or result.cost is not None:
                    await led.record_late_cost(
                        task_id,
                        attempt_id=attempt_id,
                        consumed=consumed,
                        tokens=result.tokens,
                        turn_id=result.turn_id,
                        not_started=result.not_started,
                    )
                await led.release_turn(task_id, attempt_id=attempt_id)
                return (await repo.get_task(task_id))["state"]
            task = await repo.get_task(task_id)
            if task["cancel_requested_at"] is not None:
                await led.attempt_transition(
                    attempt_id,
                    AttemptState.CANCELLED,
                    consumed=consumed if known else Decimal("0"),
                    tokens=result.tokens,
                    turn_id=result.turn_id,
                    failure_code="cancelled",
                    usage_pending=not known,
                    pending_cost=None if known else result.cost,
                )
                if task["state"] in TASK_TERMINAL:
                    return task["state"]
                return (
                    await led.transition(
                        task_id, TaskState.CANCELLED, reason={"by": "user"}
                    )
                )["state"]
            if result.file_retry_blocked:
                return await led.hold_file_retry(task, attempt_id, result)
            if result.planning_stop_unconfirmed:
                # Do not requeue or release the project while the provider may still run.
                await led.settle_unattended(
                    task_id,
                    expected_version=int(task["state_version"]),
                    reason={
                        "error": result.error,
                        "code": "data_planning_stop_unconfirmed",
                    },
                    stopped=False,
                    observed=result,
                )
                return (await repo.get_task(task_id))["state"]
            if (
                result.cost is None
                and not result.not_started
                and (result.turn_id or result.usage_known)
            ):
                return await led.hold_unpriced_turn(task, attempt_id, result)
            # 进度文字或已经提出的部分需求都不是“定数据成功”。
            # 失败、超时和中断不得把解析状态改为 ready，更不能推进第 1 步。
            if (
                result.environment_lost
                or result.error
                or result.timed_out
                or result.interrupted
                or result.stopped_by_user
            ):
                failure = result.error or (
                    "data planning timed out"
                    if result.timed_out
                    else "data planning interrupted"
                )
                await led.attempt_transition(
                    attempt_id,
                    AttemptState.FAILED,
                    consumed=consumed,
                    tokens=result.tokens,
                    turn_id=result.turn_id,
                    failure_code="environment"
                    if result.environment_lost
                    else "timeout"
                    if result.timed_out
                    else PLATFORM_FAILURE
                    if result.platform_failure
                    else "turn_error",
                    retryable=True,
                )
                if result.planning_failure:
                    why = STOP_REASONS[result.planning_failure]
                    await led.open_interaction(
                        task_id,
                        kind="input",
                        prompt=InteractionPrompt(
                            title="数据准备已暂停",
                            question=why
                            + "。本轮已结束并记录费用。请核对问题后选择重试或停止；不会自动追加预算或重新调用模型。",
                            options=[
                                {"id": "rework", "label": "重试数据准备"},
                                {"id": "stop", "label": "停止委托"},
                            ],
                            subject={
                                "step_id": DATA_STEP_ID,
                                "planning_failure": result.planning_failure,
                            },
                        ),
                        waiting_reason=WaitingReason.INPUT,
                        attempt_id=attempt_id,
                    )
                    return TaskState.WAITING
                if result.environment_lost:
                    return (
                        await led.transition(
                            task_id,
                            TaskState.WAITING,
                            waiting_reason=WaitingReason.ENVIRONMENT,
                            reason={"error": failure},
                        )
                    )["state"]
                return (
                    await led.transition(
                        task_id,
                        TaskState.FAILED,
                        reason={"error": failure, "platform": result.platform_failure},
                    )
                )["state"]
            limit = task["budget"].get("limit")
            if limit is not None and consumed > Decimal(str(limit)) - Decimal(
                str(task["budget"]["used"])
            ):
                await led.attempt_transition(
                    attempt_id,
                    AttemptState.BUDGET_EXCEEDED,
                    consumed=consumed,
                    tokens=result.tokens,
                    turn_id=result.turn_id,
                )
                return TaskState.WAITING
            declined = out_of_scope(result.final_text) if pack.intake_scope() else None
            if declined:
                return await self._out_of_scope(
                    led, repo, task, pack, data_step, attempt_id, result, declined
                )
            # 只有正常结束的轮次才接受数据计划；确实无需数据时允许空需求。
            await led.attempt_transition(
                attempt_id,
                AttemptState.COMPLETED,
                consumed=consumed,
                tokens=result.tokens,
                turn_id=result.turn_id,
                output_artifacts=[],
            )
            row = await repo.get_task_resolution(task_id)
            asked = len(pending_requests(row))
            await repo.append_event(
                session_id=str(task["session_id"]),
                kind="task",
                event_type="step/accepted",
                payload={
                    "step_id": DATA_STEP_ID,
                    "requests": asked,
                    "consumed": str(consumed),
                },
                task_id=task_id,
                attempt_id=attempt_id,
            )
            async with repo.transaction():
                row = await repo.get_task_resolution(task_id, for_update=True)
                # Confirmation can arrive while the model is finishing this turn.
                # It owns the transition to waiting; do not erase its supply poll.
                if row is not None and row["status"] == "planning":
                    await repo.update_task_resolution(task_id, status="ready")
                    row = await repo.get_task_resolution(task_id)
                if holds_task(row):
                    await led.transition(
                        task_id,
                        TaskState.WAITING,
                        waiting_reason=WaitingReason.DATA,
                        reason=_waiting_reason(row),
                    )
                    return TaskState.WAITING
            await self._requeue(led, task_id)
            return TaskState.QUEUED

    async def _answers_for_step(
        self, repo: WorkbenchStore, task: dict[str, Any], step: StepContract
    ) -> dict[str, Any]:
        """这一步已经问过用户、用户答过的：开步前的问题，和停下 / 返工时附的要求。"""
        out: dict[str, Any] = {
            "ask_before": None,
            "change_request": None,
            "proceed": False,
        }
        consumed = [
            it
            for it in await repo.list_interactions(
                session_id=str(task["session_id"]), status="consumed"
            )
            if str(it.get("task_id") or "") == str(task["id"])
            and (
                ((it.get("prompt") or {}).get("subject") or {}).get("step_id")
                == step.step_id
                or (
                    ((it.get("prompt") or {}).get("subject") or {}).get("out_of_scope")
                    and ((it.get("prompt") or {}).get("subject") or {}).get(
                        "proposed_question"
                    )
                )
            )
        ]
        for it in consumed:
            subject = (it.get("prompt") or {}).get("subject") or {}
            response = it.get("response") or {}
            if it["kind"] == "question" and subject.get("ask_before"):
                answers = (
                    response.get("answers")
                    or (response.get("answer") or {}).get("answers")
                    or {}
                )
                out["ask_before"] = {
                    q["id"]: answers.get(q["id"])
                    for q in subject.get("questions") or []
                }
            if it["kind"] == "input":
                answer = response.get("answer")
                note = None
                if isinstance(answer, dict):
                    note = answer.get("text") or answer.get("note")
                elif isinstance(answer, str):
                    note = answer
                note = note or subject.get("note")
                if note and response.get("decision") in (
                    "rework",
                    "reviewed_rework",
                    "proceed",
                ):
                    out["change_request"] = str(note)
                if (
                    subject.get("out_of_scope")
                    and response.get("decision") == "proceed"
                ):
                    proposed = subject.get("proposed_question")
                    if "proposed_question" not in subject or proposed:
                        out["proceed"] = True
                    if proposed:
                        out["change_request"] = (
                            "The user explicitly accepted this limited question: "
                            + str(proposed)
                            + "\nKeep the original question visible and disclose omitted results; "
                            "this consent does not authorize unavailable methods, data or extra budget."
                        )
        return out

    async def _out_of_scope(
        self,
        led: Ledger,
        repo: WorkbenchStore,
        task: dict[str, Any],
        pack: ExpertPack,
        step: StepContract,
        attempt_id: str,
        result: TurnResult,
        declined: dict[str, str],
    ) -> str:
        """专家说这个问题不归它：这一步不算做过、不算返工，停下问用户照做还是不做（账 130）。"""
        task_id = str(task["id"])
        await led.attempt_transition(
            attempt_id,
            AttemptState.CANCELLED,
            consumed=result.cost or Decimal("0"),
            tokens=result.tokens,
            turn_id=result.turn_id,
            failure_code="out_of_scope",
        )
        await repo.append_event(
            session_id=str(task["session_id"]),
            kind="task",
            event_type="step/out_of_scope",
            payload={"step_id": step.step_id, **declined},
            task_id=task_id,
            attempt_id=attempt_id,
        )
        name = pack.name or pack.title
        await led.open_interaction(
            task_id,
            kind="input",
            prompt=InteractionPrompt(
                title=f"这个问题看起来不归「{name}」",
                question="\n".join(
                    line
                    for line in (
                        declined["reason"],
                        f"建议：{declined['suggestion']}"
                        if declined["suggestion"]
                        else "",
                        f"可改为：{declined['proposed_question']}"
                        if declined.get("proposed_question")
                        else "",
                        "仅在你明确接受上述缩小后的问题时继续。"
                        if declined.get("proposed_question")
                        else "请修改问题或改选专家；本委托不会自动改题。"
                        if "proposed_question" in declined
                        else "要专家照做，还是不做了？",
                    )
                    if line
                ),
                options=[
                    *(
                        [{"id": "proceed", "label": "接受上述范围继续"}]
                        if declined.get("proposed_question")
                        else [{"id": "proceed", "label": "照做"}]
                        if "proposed_question" not in declined
                        else []
                    ),
                    {"id": "stop", "label": "停止本委托"},
                ],
                subject={"step_id": step.step_id, "out_of_scope": True, **declined},
            ),
            waiting_reason=WaitingReason.INPUT,
            attempt_id=attempt_id,
        )
        log.info("task %s declined as out of scope at %s", task_id, step.step_id)
        return TaskState.WAITING

    async def fail_after_crash(self, task_id: str, error: str) -> None:
        """驾驶中抛了没接住的异常：开着的尝试记失败、委托记失败，不让它停在 RUNNING 没人推。

        K19 判分崩了以后委托一直挂着，测试要等到超时才收尾。已经停下（等人、终态）的不动。
        记着取消的收成「已取消」，不算平台失败（0034 §三.1）。
        """
        async with self.stores() as repo:
            led = Ledger(repo)
            task = await repo.get_task(task_id)
            if task["state"] not in (TaskState.QUEUED, TaskState.RUNNING):
                return
            cancelled = task.get("cancel_requested_at") is not None
            attempt_id = task.get("active_attempt_id")
            if attempt_id is not None:
                attempt = await repo.get_attempt(str(attempt_id))
                if attempt["status"] in (AttemptState.CREATED, AttemptState.RUNNING):
                    await led.attempt_transition(
                        str(attempt_id),
                        AttemptState.CANCELLED if cancelled else AttemptState.FAILED,
                        failure_code="cancelled" if cancelled else PLATFORM_FAILURE,
                        retryable=False,
                    )
            if cancelled:
                await led.transition(
                    task_id, TaskState.CANCELLED, reason={"by": "user"}
                )
                return
            # 平台的事（推它的程序崩了）：测试结果里记出错，不记没过
            await led.transition(
                task_id, TaskState.FAILED, reason={"error": error, "platform": True}
            )

    async def _requeue(self, led: Ledger, task_id: str) -> bool:
        task = await led.repo.get_task(task_id)
        if task["state"] == TaskState.RUNNING:
            await led.transition(task_id, TaskState.QUEUED)
            return True
        return task["state"] == TaskState.QUEUED

    async def _hard_stop(self, led: Ledger, repo: WorkbenchStore, task_id: str) -> str:
        task = await repo.get_task(task_id)
        # 没有 Attempt 可开：直接进 WAITING(RESOURCE)，让用户追加
        await led.open_interaction(
            task_id,
            kind="resource",
            prompt=InteractionPrompt(
                title="预算不足以开始下一步",
                question="是否追加预算继续？",
                options=[
                    {"id": "topup", "label": "追加"},
                    {"id": "stop", "label": "停止"},
                ],
                subject={"budget": task["budget"]},
            ),
            waiting_reason=WaitingReason.RESOURCE,
        )
        return TaskState.WAITING

    async def _finish(
        self,
        led: Ledger,
        repo: WorkbenchStore,
        task: dict[str, Any],
        pack: ExpertPack,
    ) -> str:
        task_id = str(task["id"])
        view = await execution_for_task(repo, task)
        assert view is not None
        finals = {}
        if view.planned:
            if int(task["current_step"]) != len(view.pack.workflow):
                raise MethodPlanInvalid("not all planned instances have completed")
            results = await accepted_results(repo, task, view)
            assert view.receipt is not None
            finals = {
                key: results[instance]
                for key, instance in view.receipt.proposal.final_outputs.items()
            }
            verified = list(results.values())
            # 动态：交回列出每个最终产出；固定（SDD 0050）：照旧指向最后一步的成果
            result_art = (
                None
                if view.planned_by_model
                else results[view.receipt.proposal.steps[-1].instance_id]
            )
        else:
            result_art = await repo.get_artifact(
                task_id=task_id, name=pack.workflow[-1].output_artifact
            )
            verified = await repo.list_artifacts(task_id)
        files = sorted(
            {a["workspace_path"] for a in verified if a.get("workspace_path")}
        )
        # Remote file hashing must not hold the task lock. Recheck after it.
        fingerprints = (
            await self._fingerprints(repo, task, files)
            if files and task.get("pack_source") != "knowlab-test"
            else {}
        )
        expected_version = task["state_version"]
        async with repo.transaction():
            task = await repo.get_task(task_id, for_update=True)
            if (
                task["state"] in TASK_TERMINAL
                or task["state_version"] != expected_version
            ):
                return task["state"]
            if (
                task.get("active_attempt_id")
                or task.get("active_interaction_id")
                or task["state"] not in (TaskState.QUEUED, TaskState.RUNNING)
            ):
                return task["state"]
            if view.planned:
                await accepted_results(repo, task, view)
            attempts = dispatch_attempts(await repo.list_attempts(task_id))
            handback = {
                "did": [f"{a['step_id']}: {a['status']}" for a in attempts],
                "verified": [
                    {
                        "artifact": a["name"],
                        "version": a["version"],
                        "digest": a["digest"],
                    }
                    for a in verified
                ],
                "unknown": [],
                "files": files,
                "workspace_restore": (
                    "成稿写在项目目录：" + "、".join(files) + "；不要就删掉这些文件"
                    if files
                    else "任务运行时没有登记写出的成稿文件；如有改动见各步 Artifact 与对话里的改动面板"
                ),
                "budget": task["budget"],
            }
            if view.receipt is not None and view.planned_by_model:
                handback.update(
                    plan_version=view.receipt.version,
                    final_outputs={
                        key: {k: art[k] for k in ("id", "name", "version", "digest")}
                        for key, art in finals.items()
                    },
                )
            hb = await repo.put_artifact(
                task_id=task_id,
                attempt_id=None,
                name="handback",
                kind="handback",
                content=handback,
            )
            if fingerprints:
                await repo.add_task_outputs(
                    task_id, run_ref=task_id, files=fingerprints
                )
            if task["state"] == TaskState.QUEUED:
                await led.transition(task_id, TaskState.RUNNING)
            return (
                await led.transition(
                    task_id,
                    TaskState.SUCCEEDED,
                    terminal_result_ref=result_art["id"] if result_art else hb["id"],
                )
            )["state"]

    async def _fingerprints(
        self, repo: WorkbenchStore, task: dict[str, Any], files: list[str]
    ) -> dict[str, str | None]:
        """交付那一刻给全部成稿各取一次 sha256（本地 link 的 fs/digest，在用户电脑上算）：
        写进 knowbase 之前按它核是不是交付的那份（0043 第 2.6 节「出处照实」）。取不到的
        记 None，写的时候改看 link 报的修改时间（不晚于交付就认）；不挡交付。"""
        digest = getattr(self.deliverables, "digest", None)
        if digest is None or not files:
            return dict.fromkeys(files)
        session = await repo.get_session(str(task["session_id"]))
        out: dict[str, str | None] = {}
        for path in files:
            try:
                out[path] = await digest(
                    owner=str(task["owner_actor_id"]),
                    directory=session.get("project_root"),
                    path=path,
                )
            except Exception:  # noqa: BLE001 — 取不到不挡交付
                out[path] = None
        return out

    # ---------------- turn 输入 ----------------
    @staticmethod
    def compose(
        step: StepContract,
        question: dict[str, Any],
        inputs: dict[str, Any],
        reworks: int,
        *,
        rework_failures: list[str] | None = None,
        compact_json: bool = False,
        sealed_planning: bool = False,
        records_task: str | None = None,
        tool_task: str | None = None,
        listed_data_task: str | None = None,
        ask_before_answers: dict[str, Any] | None = None,
        change_request: str | None = None,
        user_facts: str | None = None,
        last_step: bool = False,
        folder: str | None = None,
        intake: Scope | None = None,
    ) -> str:
        separators = (",", ":") if compact_json or sealed_planning else None
        parts = [
            f"# Task runtime step: {step.title} ({step.step_id}, v{step.step_version})",
            "You are executing one step of a supervised research workflow. Do exactly this step, nothing beyond it.",
            "",
            "## The user's question",
            json.dumps(question, ensure_ascii=False, separators=separators),
            "",
        ]
        if intake:
            parts += scope_instructions(intake)
        parts += [
            "## Method for this step",
            step.method_text,
            "",
            "## Rules",
            NO_DETOUR,
            (
                "Use only the supplied planning context. Return clarify in your JSON for a human decision. "
                "The host carries that question to the user. Planning grants no execution, access or spending authority."
                if sealed_planning
                else "If you need information you cannot obtain, ask the user with the request_user_input tool "
                "when it is available. No answer, cancellation or timeout is not consent. "
                "Never assume permission to drop a requested result, replace a specified method, "
                "change scope, fetch data or spend more. Pause when that decision is necessary."
            ),
        ]
        if user_facts:
            parts += ["", "## About the user", user_facts]
        if ask_before_answers:
            parts += ["", "## Answers the user gave before this step"]
            for q in step.ask_before:
                parts.append(
                    f"- {q.question}: {ask_before_answers.get(q.id) or '(no answer)'}"
                )
        if change_request:
            parts += [
                "",
                "## The user's change request for this step",
                change_request,
                "Redo this step following the request above.",
            ]
        if step.tools:
            parts += ["", "## Tools allowed in this step", ", ".join(step.tools)]
        if inputs:
            parts += ["", "## Inputs (fixed artifact versions from earlier steps)"]
            for name, v in inputs.items():
                body = json.dumps(v["content"], ensure_ascii=False)
                parts.append(f"### {name} (v{v['version']})")
                parts.append(body[: step.input_max_chars])
                if len(body) > step.input_max_chars:
                    # 截断要说出来：不说的话，模型会把残缺的输入当成完整的
                    parts.append(
                        f"[TRUNCATED: `{name}` is {len(body)} characters, only the "
                        f"first {step.input_max_chars} are shown. Say so in your "
                        "output and do not assume what the missing part contains.]"
                    )
        if records_task:
            parts += [
                "",
                "## Records of this project (read only when needed)",
                "Earlier conversations of this project can be read with the tools "
                "list_project_conversations and read_project_conversation. Pass "
                f'task="{records_task}" on every call. Earlier deliverables are files '
                "in the project directory: read them there. Use these only when the "
                "question refers to earlier work in this project. They never replace "
                "the data tools: numbers still come from the data tools of this step.",
            ]
        if listed_data_task:
            # 清单 v2 的专家（0048）：数据由工作台调用已登记的 KnowBase 函数，钉住的就是这件委托能读的
            parts += [
                "",
                "## The data of this task",
                "The data for this task was confirmed by the user before step 1. List it "
                f'with list_inputs and read it with read_input; pass task="{listed_data_task}" '
                "on every data call. Take figures with query_facts (each row has a ref and "
                "cites material, version and page) or query_metric; find passages with "
                "search_evidence. Numbers come only from this data and the inputs above: "
                "never from memory. If the data does not contain what this step needs, "
                "ask for it with request_data and say in this step what is missing; do not "
                "guess.",
                "Keep data retrieval bounded to this step's required fields and periods. "
                "Reuse facts and exact source refs already returned for this pinned data; "
                "do not repeat an unchanged lookup or broaden it merely because it was empty. "
                "Query raw rows by labels, not standardized codes. If a printed value has "
                "no usable fact/raw ref, identify that extraction gap explicitly. Follow the "
                "author's missing-data rule (or ask the user when no rule applies); never "
                "substitute another formula or mark an unchecked item as passed. Native "
                "web search cannot repair a missing ref in this task's authorized inputs.",
            ]
            if "compute" in step.tools:
                parts += [
                    "Compute every derived number with compute, never in your head: give "
                    "fact refs (fact:… from query_facts) as its inputs and put the returned "
                    "id as compute_id next to the number. For a figure taken as is, write "
                    "its fact ref as the address. Quote passages as {material_id, page, "
                    "text} exactly as read.",
                    "As soon as inputs for independent calculations are available, execute "
                    "them with compute before investigating unrelated missing items. Use "
                    "{task, batch: [{key, name, expression, inputs}, ...]} for independent "
                    "calculations with complete refs (at most 50 rows and 500 input refs). "
                    "Keep incomplete rows out of that batch and handle them under the "
                    "author's missing-data rule. Preserve every required formula, source "
                    "version, coverage check and tolerance; batching is not permission to "
                    "omit checks. A page quotation alone is not a compute input ref.",
                ]
        if step.output_file:
            # 成稿是项目里的文件，给用户看的唯一一份（0015 §3.3）；JSON 仍回正文做机器验收
            parts += [
                "",
                "## Deliverable file",
                f"Write the deliverable of this step to `{placed(step.output_file, folder)}` (path relative "
                "to the project directory; create the folders if needed; the folder is "
                "for this request only, so files of earlier requests stay as they are). "
                + WRITE_FILE_RULES
                + " Follow the author’s deliverable instructions for its format, language and content.",
            ]
            if last_step:
                handback = f"{folder}/{HANDBACK_FILE}" if folder else HANDBACK_FILE
                parts += ["", "## Handback file", handback_rules(handback)]
        parts += [
            "",
            "## Output",
            (
                f"Return one JSON object conforming to the following JSON Schema for `{step.output_artifact}`."
                if "$defs" in step.output_schema
                else f"Produce the artifact `{step.output_artifact}` as ONE JSON object with this shape:"
            ),
            json.dumps(step.output_schema, ensure_ascii=False, separators=separators),
        ]
        if step.acceptance:
            parts += [
                "",
                "## Acceptance rules for this frozen step",
                "These are the author's existing checks, not additional methods. "
                "Use the exact field names and allowed values. A covers rule matches "
                "each source entry exactly once: copy its identity into the specified "
                "field without paraphrasing, splitting or combining entries. "
                "Put your explanation in the other output fields. "
                "Quoted evidence being present does not establish that it supports "
                "a claim; follow the author's method for that judgment.",
                json.dumps(
                    [
                        r.model_dump(mode="json", exclude_defaults=True)
                        for r in step.acceptance
                    ],
                    ensure_ascii=False,
                ),
            ]
        if reworks:
            parts += [
                "",
                f"## Note: this is rework #{reworks}; the previous attempt failed acceptance. Follow the output shape exactly.",
            ]
            if rework_failures:
                parts += ["What failed last time (fix these):"] + [
                    f"- {one_line(str(f), REWORK_FAILURE_CHARS)}"
                    for f in rework_failures[:REWORK_FAILURES_SHOWN]
                ]
        return "\n".join(parts)


def _waiting_reason(row: dict[str, Any]) -> dict[str, Any]:
    """「等数据」给页面看的：在补采哪几项，或专家新要了什么、等确认。"""
    detail = row.get("detail") or {}
    pending = [r for r in pending_requests(row) if r.get("status") == "pending"]
    if pending:
        return {
            "data": "requested",
            "requests": [r["id"] for r in pending],
            "waiting_for": [label for r in pending for label in r.get("labels") or []],
        }
    missing = [r for r in pending_requests(row) if r.get("status") == "missing"]
    if missing:
        return {
            "data": "missing",
            "missing": [item for r in missing for item in r.get("missing") or []],
        }
    return {"data": "waiting", "waiting_for": detail.get("waiting_for")}


def scope_instructions(scope: Scope) -> list[str]:
    return [
        "## First: is this question for this expert?",
        f"This expert does: {scope.does}",
        f"It does not do: {scope.does_not}",
        f"Elsewhere: {scope.elsewhere}",
        "Compare ALL requested results, subjects, periods and explicitly specified methods "
        "with the author's declared scope. Topic similarity, one available expert, a free "
        "price or a previous AI selection is not sufficient. Reading a related number "
        "does not establish the requested analytical method. Exclusions take precedence.",
        "If any necessary result is outside scope or materially ambiguous, call no tools "
        "and do not request data. Return only JSON: "
        '{"out_of_scope":true,"reason":"specific unsupported or ambiguous requirement",'
        '"suggestion":"clarify, choose another expert, use general chat or submit an idea",'
        '"proposed_question":"a concrete smaller question fully within scope, or empty string"}. '
        "A proposed smaller question is NOT accepted until the user explicitly agrees. "
        "Never silently replace DCF with revenue forecasting, a causal explanation with "
        "ratios, or a requested horizon with a different one. Do not invent a substitute "
        "when none is useful. Unconfirmed data availability alone is not a method mismatch: "
        "supported work may proceed to the normal user data confirmation process.",
        "",
    ]


def compose_data_plan(
    pack: ExpertPack,
    question: Any,
    task_id: str,
    bound: int,
    *,
    scope_change: str | None = None,
) -> str:
    """第 0 步「定数据」给模型的说明（decisions ⑭）：专家的做法、用户的问题、专家自带
    几份；用查主体、提出数据两个工具提要哪些，不开始做第 1 步。"""
    method: list[str] = []
    for n, step in enumerate(pack.workflow, start=1):
        body = step.method_text.strip()
        chunk = f"{n}. {step.title}\n{body}" if body else f"{n}. {step.title}"
        method.append(chunk)
    asked = question.get("text") if isinstance(question, dict) else str(question or "")
    scope = pack.intake_scope()
    parts = [
        f"# Step 0 of {pack.name or pack.title}: decide what data this task needs",
        "Before step 1 starts, decide which data the steps below need for this "
        "user's question, and propose it with tools. Do not start step 1, do not "
        "perform analysis, and do not restate the methods at length in this turn.",
        "",
        "## The user's question",
        str(asked or "").strip()[:4000],
        "",
        *(scope_instructions(scope) if scope and not scope_change else []),
        *(
            ["## Explicitly accepted scope change", scope_change]
            if scope_change
            else []
        ),
        "## What to do now (tools first)",
        "- Only after the scope check permits this question, and only if data is "
        "needed, begin with the necessary discovery tools. Do not calculate "
        "financial results or plan their execution before discovery. Call "
        f'find_subject(task="{task_id}", name=…) for each company or institution '
        "named in the question (never invent a code; skip subject lookup when no "
        "company or institution is involved), then finish with "
        f'request_data(task="{task_id}", needs=[…]). Do not write a long plan '
        "before the first tool call.",
        "- request_data needs: subject (code; omit for non-company items), either "
        "metrics (for numbers) or doc_type (for a document), period, reading (for "
        "documents), essential (true when required by the selected methods), "
        "and reason (why the methods need it). At most 20 items. The user confirms "
        "before anything is fetched; you cannot read the data in this turn.",
        "- list_inputs lists only data ALREADY AUTHORIZED for THIS TASK. Before "
        "confirmation an empty inputs list is normal—do not poll it. An empty list is NOT "
        "proof that the company has no data.",
        "- For financial numbers, request the numbers themselves: metrics "
        "(chart-of-accounts codes from describe_items), subject, a fixed period and, "
        "if needed, consolidation, duration and disclosure. Do not name a supplier or "
        "write source_query: the data service chooses where and how to get them. "
        "Do not request report PDFs merely because a "
        "number is missing. Do not substitute an excerpt or link for an annual "
        "report PDF required by the author. "
        "The data service resolves existing materials before deciding "
        "what needs collecting. Do not read report pages or use built-in web "
        "search for financial values in this turn. Call each discovery for the "
        "same arguments once; after "
        "request_data succeeds, end the turn immediately.",
        "- Match reading to downstream tools: original is the source file, pages is "
        "page-indexed text, text is body text, and table is extracted facts. If a "
        "later step uses compute, also request a fact-producing reading (table) as "
        "well as any original/pages evidence it needs. "
        "A PDF or body-text reading does not imply query_facts/raw fact refs exist; "
        "page numbers are not compute inputs.",
        "- Ask for peer companies when later steps compare with them. Respect "
        "conditional scope: no forecast-only inputs unless the question needs "
        "forecasting, unless the author explicitly requires that analysis. If no data "
        "is needed, propose nothing and call no discovery tools.",
        "- End with one sentence on what you proposed and why.",
        "",
        "## Later steps (reference only — do not execute)",
        *method,
    ]
    if bound:
        parts += [
            "",
            f"The expert also brings {bound} item(s) of its own, chosen by its author; "
            "they are already there for the steps. Do not ask for them.",
        ]
    return "\n".join(parts)
