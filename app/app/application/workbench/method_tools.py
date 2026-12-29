"""Verify dynamic MCP calls against the authenticated app-server event stream.

Model arguments and MCP metadata alone are not authority. The accepted plan,
active Attempt, turn/start response and observed tool event must agree. No
global sandbox configuration, additional model client or parallel task ledger.
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.execution_plan import (
    active_method_step,
    execution_for_task,
    is_dynamic,
)
from app.application.workbench.ledger import Ledger
from app.application.workbench.records import as_id
from app.application.workbench.tool_invocation import (
    ToolInvocation,
    observation,
    verify_tool_invocation,
)
from app.domain.workbench.errors import RecordsRefused
from app.domain.workbench.platform_tools import DATA_PLANNING_TOOLS
from app.domain.workbench.states import AttemptState, TaskState, Wheel

SERVER = "sunmoon_workbench"


async def capture_attempt(repo: WorkbenchStore, thread_id: str):
    """Capture the expected identity before sending turn/start, never from args."""
    session = await repo.get_session_by_thread(thread_id)
    if not session or not session.get("active_task_id"):
        return None
    task = await repo.get_task(str(session["active_task_id"]))
    if (
        session["wheel"] != Wheel.runtime
        or task["state"] != TaskState.RUNNING
        or task.get("cancel_requested_at")
        or not task.get("active_attempt_id")
    ):
        raise RecordsRefused("no active expert execution")
    return str(task["id"]), str(task["active_attempt_id"])


async def bind_turn(
    repo: WorkbenchStore,
    expected: tuple[str, str],
    thread_id: str,
    turn_id: str,
    *,
    execution_tools: list[str] | None = None,
) -> bool:
    """Bind only the turn/start response; leave turn_ids for atomic fee settlement."""
    task_id, attempt_id = expected
    async with repo.transaction():
        task = await repo.get_task(task_id, for_update=True)
        session = await repo.get_session(str(task["session_id"]))
        if (
            task["state"] != TaskState.RUNNING
            or task.get("cancel_requested_at")
            or str(task.get("active_attempt_id")) != attempt_id
            or session["wheel"] != Wheel.runtime
            or str(session.get("active_task_id")) != task_id
            or session.get("thread_id") != thread_id
        ):
            return False
        attempt = await repo.get_attempt(attempt_id, for_update=True)
        refs = dict(attempt.get("refs") or {})
        if (
            str(attempt["task_id"]) != task_id
            or attempt["status"] not in (AttemptState.CREATED, AttemptState.RUNNING)
            or task.get("thread_id") not in (None, thread_id)
            or attempt.get("thread_id") not in (None, thread_id)
            or (refs.get("runtime_turn_id") and not attempt.get("thread_id"))
            or refs.get("runtime_turn_id") not in (None, turn_id)
        ):
            return False
        if attempt["status"] == AttemptState.CREATED:
            await Ledger(repo).attempt_transition(attempt_id, AttemptState.RUNNING)
        if not refs.get("runtime_turn_id"):
            refs["execution_tools"] = execution_tools
        refs["runtime_turn_id"] = turn_id
        await repo.update_attempt(attempt_id, thread_id=thread_id, refs=refs)
        return True


class MethodToolGuard:
    def __init__(
        self,
        repo: WorkbenchStore,
        *,
        owner: str,
        sandbox: str,
        observe_seconds: float = 2,
        resource_delegations=(),
    ):
        self.repo, self.owner, self.sandbox = repo, owner, sandbox
        self.observe_seconds = observe_seconds
        from app.domain.workbench.resource_delegation import ResourceDelegationCatalog

        self.resource_delegations = ResourceDelegationCatalog(resource_delegations)

    async def check(
        self, name: str, args: dict[str, Any], meta: Any
    ) -> tuple[ToolInvocation, str | None]:
        invocation = await verify_tool_invocation(
            self.repo,
            owner=self.owner,
            sandbox=self.sandbox,
            server=SERVER,
            name=name,
            arguments=args,
            meta=meta,
            observe_seconds=self.observe_seconds,
        )
        turn_id = invocation.turn_id
        deadline = asyncio.get_running_loop().time() + self.observe_seconds
        # Re-read mutable identity after waiting. Other chats may still operate,
        # but cannot name this or any other thread's active task/data session.
        session = await self.repo.get_session(invocation.session_id)
        active = session.get("active_task_id")
        source_attempt = await self.repo.attempt_for_runtime_turn(
            session_id=str(session["id"]),
            thread_id=invocation.thread_id,
            turn_id=turn_id,
        )
        if source_attempt and (
            str(active) != str(source_attempt["task_id"])
            or source_attempt["status"]
            not in (AttemptState.CREATED, AttemptState.RUNNING)
        ):
            raise RecordsRefused("this execution is no longer active")
        if args.get("task") and as_id(args["task"], "task") != str(active):
            raise RecordsRefused("the task does not belong to this execution")
        if (
            name != "read_project_conversation"
            and args.get("conversation")
            and (
                session["wheel"] != Wheel.user
                or as_id(args["conversation"], "conversation") != str(session["id"])
            )
        ):
            raise RecordsRefused("the data session does not belong to this execution")
        if not active:
            while True:
                async with observation(self.repo, self.observe_seconds):
                    if await self.repo.is_accepted_user_turn(
                        session_id=str(session["id"]),
                        thread_id=invocation.thread_id,
                        turn_id=turn_id,
                    ):
                        break
                if asyncio.get_running_loop().time() >= deadline:
                    raise RecordsRefused("this is not an accepted user turn")
                await asyncio.sleep(0.05)
            session = await self.repo.get_session(str(session["id"]))
            if (
                session["wheel"] != Wheel.user
                or session.get("active_task_id")
                or session.get("thread_id") != invocation.thread_id
            ):
                raise RecordsRefused("the conversation is no longer user-driven")
            return invocation, None
        task = await self.repo.get_task(str(active), owner_actor_id=self.owner)
        if (
            session["wheel"] != Wheel.runtime
            or task["state"] != TaskState.RUNNING
            or task.get("cancel_requested_at")
            or task.get("paused_at")
            or task.get("active_interaction_id")
            or not task.get("active_attempt_id")
        ):
            raise RecordsRefused("the method is not running")
        attempt_id = str(task["active_attempt_id"])
        while True:
            async with observation(self.repo, self.observe_seconds):
                task = await self.repo.get_task(str(active), owner_actor_id=self.owner)
                if str(task.get("active_attempt_id")) != attempt_id:
                    raise RecordsRefused("the active execution changed")
                attempt = await self.repo.get_attempt(attempt_id)
                if (attempt.get("refs") or {}).get("runtime_turn_id"):
                    break
            if asyncio.get_running_loop().time() >= deadline:
                raise RecordsRefused("the execution turn has not been verified")
            await asyncio.sleep(0.05)
        source_attempt = await self.repo.attempt_for_runtime_turn(
            session_id=str(session["id"]),
            thread_id=invocation.thread_id,
            turn_id=turn_id,
        )
        if (
            not source_attempt
            or str(source_attempt["id"]) != str(attempt["id"])
            or task["state"] != TaskState.RUNNING
            or task.get("cancel_requested_at")
            or task.get("paused_at")
            or task.get("active_interaction_id")
            or (attempt.get("refs") or {}).get("runtime_turn_id") != turn_id
            or attempt["status"] not in (AttemptState.CREATED, AttemptState.RUNNING)
            or str(attempt["task_id"]) != str(task["id"])
        ):
            raise RecordsRefused("this call is not from the active execution turn")
        if attempt["step_id"] == "data-plan":
            allowed = DATA_PLANNING_TOOLS
        elif (attempt.get("refs") or {}).get("kind") == "method_step":
            view = await execution_for_task(self.repo, task)
            assert view is not None
            step = await active_method_step(self.repo, task, view)
            assert step is not None
            allowed = frozenset(step.tools)
        elif not is_dynamic(task):
            view = await execution_for_task(self.repo, task)
            step = view.pack.step(int(task["current_step"])) if view else None
            if (
                step is None
                or attempt["step_id"] != step.step_id
                or attempt["step_version"] != step.step_version
            ):
                raise RecordsRefused("execution differs from its fixed step contract")
            allowed = frozenset(step.tools)
        else:
            allowed = frozenset()  # A plan proposal cannot run any tools.
        if name not in allowed:
            raise RecordsRefused("this tool is not selected for the active method")
        from app.application.workbench.method_capabilities import (
            check_runtime_method,
            method_scope,
        )

        scope = await method_scope(self.repo, self.owner, session)
        if scope and (scope["requirements"].tools or scope["requirements"].skills):
            selected = await self.repo.capability_selection(
                self.owner, invocation.session_id
            )
            runtime = selected["runtime"]
            if runtime.get("aborted") or runtime.get("turn_id") != turn_id:
                raise RecordsRefused(
                    "method capability authorization is no longer active"
                )
            await check_runtime_method(
                self.repo,
                self.owner,
                session,
                runtime,
                resource_delegations=self.resource_delegations,
            )
        if (
            name != "read_project_conversation" and args.get("conversation")
        ) or args.get("scope") == "market":
            raise RecordsRefused("this method may only use its task's data grant")
        if name not in {"describe_items", "lookup"} and args.get("task") != str(
            task["id"]
        ):
            raise RecordsRefused("give the active task id")
        return invocation, str(active)
