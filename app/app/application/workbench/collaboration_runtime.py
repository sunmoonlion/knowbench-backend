"""Upper runtime shared by the API and runner, with no process-local work state.

Only trusted backend code can register implementations or request continuation.
The existing transaction stores each choice with the task/turn that owns it.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4, uuid5

from app.application.ports.workbench import WorkbenchStore, WorkbenchStores
from app.application.workbench.default_agent import Assignment, DefaultAgent
from app.domain.workbench.ai_roles import (
    INTERACTOR,
    NO_AI,
    REVIEWER,
    ExecutionDuty,
    Role,
    RoleUnavailable,
    instruction_role,
    resolve_role,
)
from app.domain.workbench.bounded_turn import same_turn
from app.domain.workbench.collaboration_rules import (
    CollaborationRules,
    require_separate_member,
)
from app.domain.workbench.errors import RuntimeCapabilityGap, StaleStateVersion
from app.domain.workbench.formal_execution import uses_host_driver
from app.domain.workbench.states import TASK_TERMINAL, AttemptRole

log = logging.getLogger(__name__)


def review_participant(task_id: str, member: str) -> str:
    """Blind and comparison phases refer to the same member of this work."""
    return str(uuid5(UUID(task_id), "review-member:" + member))


def _trace(action: str, assignment: Assignment, task_id: str | None = None) -> None:
    # Correlate API and runner with opaque, server-generated IDs only.
    log.info(
        "agent_dispatch action=%s definition_id=%s definition_version=%s "
        "work_id=%s participant_id=%s task_id=%s ai_role=%s role_version=%s",
        action,
        assignment.definition_id,
        assignment.definition_version,
        assignment.work_id,
        assignment.participant_id,
        task_id,
        assignment.ai_role,
        assignment.role_version,
    )


@dataclass(frozen=True)
class AgentDefinition:
    definition_id: str
    version: str
    implementation: type[DefaultAgent]
    # Explicit opt-in for a release with identical step, permission, fee and delivery contracts.
    compatible_from: frozenset[str] = frozenset()


class AgentUnavailable(RuntimeCapabilityGap):
    code = "agent_unavailable"

    def __init__(
        self, message: str = "原 Agent 版本暂不可用，已保留进度，等待平台恢复兼容版本。"
    ):
        super().__init__(message)


class IdentityNotOpen(AgentUnavailable):
    code = "agent_identity_not_open"

    def __init__(self):
        super().__init__("暂未开放指定长期智能体执行。请回到原事项核对执行目标。")


# These are routing fields, not words to scan for in free text or attachments.
TARGET_FIELDS = (
    "agent_id",
    "agent_target",
    "target_agent_id",
    "agentId",
    "agentTarget",
    "targetAgentId",
)


def reject_identity(payload: dict) -> None:
    assigned = payload.get("agent_dispatch")
    if any(k in payload for k in TARGET_FIELDS) or (
        isinstance(assigned, dict) and any(k in assigned for k in TARGET_FIELDS)
    ):
        raise IdentityNotOpen()


@dataclass(frozen=True)
class CollaborationRuntime:
    """Register definitions once, then create a separate bound Agent for each invocation."""

    default: AgentDefinition | None
    retained: tuple[AgentDefinition, ...] = ()

    delegates: tuple[AgentDefinition, ...] = ()

    @property
    def targets(self) -> tuple[str, ...]:
        return tuple(
            agent.definition_id for agent in (self.default, *self.delegates) if agent
        )

    def turn_versions(self) -> dict[str, list[str]]:
        """Versions a user turn can still enter on this worker, grouped by target."""
        try:
            if resolve_role(INTERACTOR.id, INTERACTOR.version) != INTERACTOR:
                return {}
        except RoleUnavailable:
            return {}
        versions = {}
        for target in self.targets:
            active = self.select(target=target)
            retained = {d.version for d in self.retained if d.definition_id == target}
            versions[target] = sorted(
                {active.version, *active.compatible_from, *retained}
            )
        return versions

    def select(
        self, prior: Assignment | None = None, *, target: str | None = None
    ) -> AgentDefinition:
        if prior:
            if prior.agent_id is not None:
                raise IdentityNotOpen()
            if target is not None and target != prior.definition_id:
                raise StaleStateVersion(
                    "Agent target differs from the accepted assignment"
                )
            target = prior.definition_id
        if target is None:
            if self.default is None:
                raise AgentUnavailable()
            return self.default
        active = next(
            (
                d
                for d in (self.default, *self.delegates)
                if d and d.definition_id == target
            ),
            None,
        )
        if active is None:
            raise AgentUnavailable()
        if prior is None or prior.definition_version == active.version:
            return active
        for old in self.retained:
            if old.definition_id == target and old.version == prior.definition_version:
                return old
        if prior.definition_version not in active.compatible_from:
            raise AgentUnavailable()
        return active

    def create_agent(
        self,
        work_id: str,
        role: Role | None,
        prior: Assignment | None = None,
        *,
        target: str | None = None,
    ) -> DefaultAgent:
        definition = self.select(prior, target=target)
        if prior and (prior.ai_role is not None or prior.role_version is not None):
            prior.require_role()
        if prior is None:
            prior = Assignment(
                definition_id=definition.definition_id,
                definition_version=definition.version,
                work_id=work_id,
            )
        assignment = prior.model_copy(
            update={"definition_version": definition.version}
        ).for_role(role, human_role="session_owner" if role == INTERACTOR else None)
        return definition.implementation(assignment)

    def admit_conversation(
        self, target: str, *, ai_role: Role, rules: CollaborationRules | None = None
    ) -> Assignment:
        """The user conversation entry point always requests the interactor."""
        if ai_role != INTERACTOR:
            raise RoleUnavailable()
        assignment = self.create_agent(str(uuid4()), ai_role, target=target).assignment
        assignment = assignment.model_copy(update={"collaboration": rules})
        _trace("assign_turn", assignment)
        return assignment

    def prepare_command(self, target: str, kind: str, payload: dict) -> dict:
        """Bind new in-process requests before enqueue. The worker never assigns a missing target."""
        reject_identity(payload)
        if kind == "turn.start":
            if "agent_dispatch" not in payload:
                raise RoleUnavailable()
            supplied = Assignment.model_validate(payload["agent_dispatch"])
            if (
                supplied.require_role() != INTERACTOR
                or supplied.human_role != "session_owner"
                or supplied.role_phase
                or not supplied.planned_model
            ):
                raise RoleUnavailable()
            self.select(supplied, target=target)
        return payload

    def resume_turn(self, payload: dict, target: str) -> DefaultAgent:
        reject_identity(payload)
        if "agent_dispatch" not in payload:
            raise StaleStateVersion("Conversation assignment missing")
        prior = Assignment.model_validate(payload["agent_dispatch"])
        if (
            prior.require_role() != INTERACTOR
            or prior.human_role != "session_owner"
            or prior.role_phase
            or not prior.planned_model
        ):
            raise StaleStateVersion("Conversation assignment missing")
        agent = self.create_agent(
            prior.work_id, prior.require_role(), prior, target=target
        )
        _trace("dispatch_turn", agent.assignment)
        return agent

    async def admit_task(
        self,
        repo: WorkbenchStore,
        task: dict,
        *,
        continuation_of: str | None,
        target: str,
    ) -> Assignment:
        # A task can contain several duties or no inference at all. Only a
        # concrete turn/attempt receives an AI role and a model selection.
        if not continuation_of:
            assignment = self.create_agent(
                str(task["id"]), None, target=target
            ).assignment.model_copy(
                update={
                    "participant_id": str(uuid4()),
                    "collaboration": await repo.collaboration_rules(
                        str(task["owner_actor_id"])
                    ),
                }
            )
            _trace("assign_task", assignment, str(task["id"]))
            return assignment
        # This argument only comes from a trusted in-process call. Never follow
        # origin_task, participant_id or an agent name in the user's request.
        root = await repo.get_task(
            continuation_of, owner_actor_id=task["owner_actor_id"], for_update=True
        )
        if (
            str(root["session_id"]) != str(task["session_id"])
            or root["tenant"] != task["tenant"]
        ):
            raise StaleStateVersion("Continuation belongs to another work item")
        prior, paused = await assignment_for(repo, continuation_of)
        if paused or prior is None:
            raise AgentUnavailable()
        bound = self.create_agent(
            continuation_of, None, prior, target=target
        ).assignment
        if not prior.participant_id:
            bound = bound.model_copy(update={"participant_id": str(uuid4())})
            # An empty directory lookup may have no participant.
            # Its first actual AI request establishes the link for later rounds.
            await record(repo, root, "agent/assigned", bound)
        _trace("continue_task", bound, str(task["id"]))
        return bound

    async def drive_task(
        self,
        stores: WorkbenchStores,
        task_id: str,
        runtime: Callable[[str], Awaitable[str]],
    ) -> str:
        async with stores() as repo, repo.transaction():
            task = await repo.get_task(task_id, for_update=True)
            if task["state"] in TASK_TERMINAL or task.get("paused_at"):
                return task["state"]
            prior, paused = await assignment_for(repo, task_id)
            session = await repo.get_session(
                str(task["session_id"]), owner_actor_id=str(task["owner_actor_id"])
            )
            try:
                if prior is None:
                    raise AgentUnavailable()
                agent = self.create_agent(
                    task_id, None, prior, target=session["agent_target"]
                )
                replacing = (
                    prior.definition_version != agent.assignment.definition_version
                )
                if replacing and (
                    task.get("active_attempt_id") or task.get("active_interaction_id")
                ):
                    # An outstanding call must be reconciled by its original owner.
                    raise AgentUnavailable()
            except (AgentUnavailable, RoleUnavailable):
                if not paused:
                    await record(repo, task, "agent/paused", prior)
                return task["state"]
            if replacing or paused:
                await record(repo, task, "agent/assigned", agent.assignment)
        # Never hold a lock over model, tool or remote I/O.
        _trace("dispatch_task", agent.assignment, task_id)
        from app.application.workbench.commission_control import (
            ScheduleChanged,
            driver_revision,
        )

        handle = driver_revision.set((task_id, task["control_revision"]))
        try:
            return await agent.drive(task_id, runtime)
        except ScheduleChanged:
            async with stores() as repo:
                return (await repo.get_task(task_id))["state"]
        finally:
            driver_revision.reset(handle)

    async def attempt_assignment(
        self,
        repo: WorkbenchStore,
        task: dict,
        role: AttemptRole,
        meta: dict[str, Any],
        *,
        human_role: str,
        ai_role: ExecutionDuty,
    ) -> dict:
        """Validate the duty requested by the trusted caller. Never infer it from a prompt."""
        reject_identity(meta)
        if human_role != "not_required" or role == AttemptRole.competitor:
            raise RoleUnavailable()
        phase = meta.get("review_phase")
        if "instruction_quote" in meta:
            if not same_turn(
                task.get("pack_source"), meta["instruction_quote"].get("caller")
            ):
                raise RoleUnavailable()
            if ai_role != instruction_role(phase, purpose=task.get("pack_source")):
                raise RoleUnavailable()
        elif phase is not None or "review_member" in meta:
            raise RoleUnavailable()
        elif ai_role == NO_AI and role == AttemptRole.execute:
            # A program-only record can never be used to authorize a Codex turn.
            prior, paused = await assignment_for(repo, str(task["id"]))
            if paused or prior is None:
                raise AgentUnavailable()
            self.select(prior)
            if prior.ai_role is not None or prior.role_version is not None:
                raise RoleUnavailable()
            return {"human_role": human_role, "ai_role": NO_AI}
        elif uses_host_driver(task):
            raise RoleUnavailable()
        if role in (AttemptRole.acceptance, AttemptRole.judge) and ai_role != REVIEWER:
            raise RoleUnavailable()
        if (
            not isinstance(ai_role, Role)
            or resolve_role(ai_role.id, ai_role.version) != ai_role
        ):
            raise RoleUnavailable()
        task_id = str(task["id"])
        prior, paused = await assignment_for(repo, task_id)
        if paused or prior is None:
            raise AgentUnavailable()
        self.select(prior)
        if (
            not prior.participant_id
            or prior.ai_role is not None
            or prior.role_version is not None
        ):
            raise RoleUnavailable()
        assignment = prior.for_role(ai_role, human_role="not_required", phase=phase)
        if "instruction_quote" in meta:
            assignment = assignment.bind_instruction(meta["instruction_quote"])
        elif "formal_model_probe" in meta:
            from app.application.workbench.trial_models import probe_assignment

            assignment = await probe_assignment(repo, task, assignment)
        else:
            assignment = assignment.bind(
                await repo.get_prefs(str(task["owner_actor_id"]))
            )
        if "instruction_quote" in meta and (member := meta.get("review_member")):
            require_separate_member(
                prior.collaboration,
                await repo.collaboration_rules(str(task["owner_actor_id"])),
            )
            # Only the approved graph introduces an independent participant.
            # Blind and comparison rounds keep the same reviewer in this work.
            assignment = assignment.model_copy(
                update={"participant_id": review_participant(task_id, member)}
            )
        _trace("assign_attempt", assignment, task_id)
        return {"agent_dispatch": assignment.record()}


# Both API and runner import the same code registration. Persisted assignments
# are the handoff across processes, not a shared singleton of mutable agents.
runtime = CollaborationRuntime(
    default=AgentDefinition("knowbench.default", "1", DefaultAgent)
)


async def assignment_for(
    repo: WorkbenchStore, task_id: str
) -> tuple[Assignment | None, bool]:
    events = await repo.list_task_events(
        task_id, types=("task/received", "agent/assigned", "agent/paused")
    )
    if not events:
        return None, False
    received = events[0]
    duties = (received["payload"].get("human_role"), received["payload"].get("ai_role"))
    if received["type"] != "task/received" or duties not in (
        ("per_step", "per_step"),
        ("session_owner", "not_required"),  # Completed directory lookup.
    ):
        raise RoleUnavailable()
    last = events[-1]
    data = last["payload"].get("agent_dispatch")
    return (
        Assignment.model_validate(data) if data is not None else None,
        last["type"] == "agent/paused",
    )


async def check_review_rules(repo: WorkbenchStore, task: dict) -> None:
    """An older assignment keeps its terms. Later restrictions can still stop a new operation."""
    prior, _ = await assignment_for(repo, str(task["id"]))
    require_separate_member(
        prior.collaboration if prior else None,
        await repo.collaboration_rules(str(task["owner_actor_id"])),
    )


async def record(
    repo: WorkbenchStore, task: dict, event: str, assignment: Assignment | None
):
    await repo.append_event(
        session_id=str(task["session_id"]),
        task_id=str(task["id"]),
        kind="task",
        event_type=event,
        payload={
            "agent_dispatch": assignment.record() if assignment else None,
            "step": task["current_step"],
        },
    )
