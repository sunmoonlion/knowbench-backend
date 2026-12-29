from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import (
    IdempotencyConflict,
    NotFound,
    ProjectBusy,
    StaleStateVersion,
)
from app.domain.workbench.projects import (
    HANDS_ON,
)
from app.domain.workbench.scheduling import LOOKUP_PROFILE, ProjectLane
from app.domain.workbench.states import TURN_HOLD_SECONDS
from app.infrastructure.workbench.command_scope import (
    _DEVICE_AVAILABLE,
    _OCCUPYING,
)
from app.infrastructure.workbench.commission_budget import (
    pending_script,
)
from app.infrastructure.workbench.owner_visibility import (
    ACTIONABLE,
    hidden_session,
    hidden_task,
    owner_wait,
    task_projection,
    task_row,
    visible_browser_event,
)
from app.infrastructure.workbench.transaction_support import _j
from app.infrastructure.workbench.usage_outbox import capture


class TaskAttempts:
    session: AsyncSession
    bind_budget: Callable[..., Awaitable[None]]
    browser_view: bool
    enqueue_command: Callable[..., Awaitable[str]]
    lock_budget: Callable[..., Awaitable[None]]
    project_method_attempt: Callable[..., Awaitable[None]]
    update_method_call_state: Callable[..., Awaitable[None]]

    async def find_task_by_idempotency(
        self, *, tenant: str, owner_actor_id: str, profile_id: str, idempotency_key: str
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                """SELECT t.* FROM workbench_tasks t
                   LEFT JOIN workbench_budget_members m ON m.task_id=t.id
                   WHERE tenant=:t AND owner_actor_id=:o AND profile_id=:p
                     AND (t.idempotency_key=:k OR m.received_key=:k) LIMIT 2"""
            ),
            {"t": tenant, "o": owner_actor_id, "p": profile_id, "k": idempotency_key},
        )
        rows = r.mappings().all()
        if len(rows) > 1:
            raise IdempotencyConflict("Ambiguous original request")
        return dict(rows[0]) if rows else None

    async def unresolved_match(self, owner: str, project: str, question: str) -> bool:
        # Historical rows without a provable original request ID are read-only.
        # The text can stop a risky replay but can never prove a task's identity.
        return bool(
            await self.session.scalar(
                text("""
          SELECT EXISTS(SELECT FROM workbench_tasks t
              LEFT JOIN workbench_budget_members m ON m.task_id=t.id
              WHERE t.tenant='default' AND t.owner_actor_id=:owner AND t.project_id=:project
                AND t.profile_id='FIND_EXPERT' AND t.profile_version='5'
                AND m.received_key IS NULL AND t.original_input#>>'{input,text}'=:question)
        """),
                dict(owner=owner, project=project, question=question),
            )
        )

    async def insert_task(
        self,
        task: dict[str, Any],
        *,
        budget_parent: str | None = None,
        confirmed: bool = False,
    ) -> None:
        cols = list(task.keys())
        json_cols = {
            "original_input",
            "acceptance_contract",
            "execution_policy",
            "budget",
            "rejection",
            "pack_snapshot",
        }
        values = ", ".join(
            f"cast(:{c} as jsonb)" if c in json_cols else f":{c}" for c in cols
        )
        params = {
            c: (_j(task[c]) if c in json_cols and task[c] is not None else task[c])
            for c in cols
        }
        try:
            async with self.session.begin_nested():
                await self.session.execute(
                    text(
                        f"insert into workbench_tasks ({', '.join(cols)}) values ({values})"
                    ),
                    params,
                )
                await self.bind_budget(task, budget_parent, confirmed)
        except IntegrityError as exc:
            if "uq_workbench_tasks_project_active" in str(exc.orig):
                raise ProjectBusy(
                    "the expert is already working on something in this project"
                ) from None
            raise

    async def list_tasks(
        self,
        *,
        owner_actor_id: str,
        session_id: str | None = None,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = (
            f"select {task_projection(self.browser_view)} from workbench_tasks t where owner_actor_id = :o"
            + (" and not " + hidden_task("t") if self.browser_view else "")
            + (" and session_id = :s" if session_id else "")
            + (" and project_id = :p" if project_id else "")
            + " order by created_at desc"
        )
        r = await self.session.execute(
            text(sql), {"o": owner_actor_id, "s": session_id, "p": project_id}
        )
        return [task_row(m) for m in r.mappings().all()]

    async def commission_tasks(
        self, *, owner_actor_id: str, project_id: str | None = None
    ) -> list[dict[str, Any]]:
        """One snapshot of visible tasks and the host's original relationship receipts.

        The project is the smallest safe read scope because historical question
        revisions could create a new conversation in the same project.
        """
        stmt = text(f"""
            select t.*, evidence.links, evidence.work_id, evidence.ended, evidence.partial,
              greatest(t.created_at, evidence.activity_at, delivery.created_at) as activity_at,
              delivery.created_at as delivered_at, delivery.name as delivery_name,
              delivery.version as delivery_version, delivery.digest as delivery_digest,
              (exists(select 1 from workbench_attempts a where a.task_id=t.id
                     and a.refs ? 'usage_pending')
               or exists(select from workbench_budget_ledger hold where hold.task_id=t.id
                     and {pending_script("hold")})) as cost_pending,
              (select coalesce(sum(b.amount),0) from workbench_budget_ledger b
                 where b.task_id=t.id and b.entry='consume') as consumed,
              array(select i.id::text from workbench_interactions i
                 where i.task_id=t.id and i.session_id=s.id
                   and i.status='pending' and (i.expires_at is null or i.expires_at>statement_timestamp())
                   and {owner_wait("i", True)} and {ACTIONABLE}
                 order by i.expires_at nulls last,i.created_at,i.id) as pending_ids
            from workbench_tasks t
            join workbench_sessions s on s.id=t.session_id and s.owner_actor_id=t.owner_actor_id
              and s.project_id=t.project_id and s.archived_at is null and s.kind='expert'
            join workbench_projects p on p.id=s.project_id and p.owner_actor_id=t.owner_actor_id
              and p.archived_at is null and p.purpose <> 'knowlab-test'
            left join workbench_artifacts delivery on delivery.task_id=t.id
              and delivery.id::text=t.terminal_result_ref::text and t.profile_id <> 'FIND_EXPERT'
              and t.state='SUCCEEDED' and (t.pack_source <> 'formal-expert' or delivery.name='expert_delivery')
            cross join lateral (
              select jsonb_agg(jsonb_build_object(
                  'role', case e.event_type
                    when 'task/formal_expert_revised' then 'revision'
                    when 'task/temporary_planning_round' then 'planning'
                    when 'task/formal_expert_execution_confirmed' then 'execution' end,
                  'child', case when e.event_type='task/temporary_planning_round'
                     then e.payload->>'planning_task' else e.payload->>'task_id' end,
                  'digest',e.payload->>'snapshot_digest'
                ) order by e.cursor) filter(where
                  e.event_type in ('task/formal_expert_revised','task/formal_expert_execution_confirmed')
                  or (e.event_type='task/temporary_planning_round' and e.payload->>'planning_task' is not null)
                ) as links,
                max(e.payload->'agent_dispatch'->>'work_id') filter(where e.event_type='task/received') as work_id,
                bool_or(e.event_type='task/formal_expert_ended') as ended,
                count(distinct e.payload->>'step') filter(where e.event_type='task/partial_branch_received') as partial,
                max(e.created_at) filter(where e.event_type in (
                    'task/received','task/state','task/cancel_requested','task/formal_expert_revised',
                    'task/formal_expert_execution_confirmed','task/temporary_planning_round',
                    'task/temporary_plan_adopted','task/formal_expert_selected','task/formal_expert_ended',
                    'task/formal_expert_preparation','task/partial_branch_received',
                    'step/accepted','step/deliverable','interaction/opened','interaction/consumed'
                )) as activity_at
              from workbench_session_events e where e.task_id=t.id and e.session_id=s.id
                and {visible_browser_event()}
            ) evidence
            where t.owner_actor_id=:owner and not {hidden_task("t")} and not {hidden_session("s")}
            {"and p.id=:project" if project_id else ""}
        """)
        result = await self.session.execute(
            stmt, {"owner": owner_actor_id, "project": project_id}
        )
        return [dict(row) for row in result.mappings()]

    async def active_task_of_project(
        self, project_id: str, *, lane: ProjectLane | None = None
    ) -> dict[str, Any] | None:
        """这个项目里专家还在做的那件事；没有就是 None。"""
        r = await self.session.execute(
            text(
                f"""select * from workbench_tasks a where project_id = :p and {_OCCUPYING}
                   {"and (a.profile_id = :lookup_profile) = :lookup" if lane is not None else ""}
                   order by created_at limit 1"""
            ),
            {
                "p": project_id,
                "hold": TURN_HOLD_SECONDS,
                "lookup_profile": LOOKUP_PROFILE,
                "lookup": lane == "lookup",
            },
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def next_queued_task(
        self, project_id: str, *, lane: ProjectLane = "execution"
    ) -> dict[str, Any] | None:
        """这个项目里排在后面还没开始的专家委托，最早的那一件（0017：同一项目一次一位）。"""
        r = await self.session.execute(
            text(
                """select * from workbench_tasks where project_id = :p and state = 'RECEIVED' and paused_at is null
                   and (profile_id = :lookup_profile) = :lookup
                   and coalesce(original_input->'client_context'->>'queued_behind', '') <> ''
                   order by created_at limit 1 for update skip locked"""
            ),
            {
                "p": project_id,
                "lookup_profile": LOOKUP_PROFILE,
                "lookup": lane == "lookup",
            },
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def queue_environment_recovery(
        self, environment_id: str, *, owner_actor_id: str
    ) -> int:
        rows = await self.session.execute(
            text(
                f"""select t.id, t.session_id, s.sandbox_id
                   from workbench_tasks t join workbench_sessions s on s.id = t.session_id
                   where s.environment_id = :env and s.owner_actor_id = :owner
                     and t.owner_actor_id = :owner and s.active_task_id = t.id
                     and t.environment_id = s.environment_id and t.project_id = s.project_id
                     and t.project_root = s.project_root and s.kind = any(:hands_on)
                     and {_DEVICE_AVAILABLE}
                     and s.wheel = 'runtime' and t.state = 'WAITING'
                     and t.waiting_reason = 'ENVIRONMENT' and t.cancel_requested_at is null and t.paused_at is null
                     and t.active_attempt_id is null and t.active_interaction_id is null
                   order by t.id for update of t"""
            ),
            {
                "env": environment_id,
                "owner": owner_actor_id,
                "hands_on": list(HANDS_ON),
            },
        )
        queued = 0
        for row in rows.mappings().all():
            # task 锁串行化同一任务的两个对账者；第二条语句会看到先提交的命令。
            present = await self.session.execute(
                text(
                    """select 1 from workbench_commands where session_id = :session
                       and kind = 'task.reconnect' and status in ('pending', 'claimed')
                       and payload->>'task_id' = :task limit 1"""
                ),
                {"session": row["session_id"], "task": str(row["id"])},
            )
            if present.scalar_one_or_none() is not None:
                continue
            await self.enqueue_command(
                session_id=str(row["session_id"]),
                sandbox_id=str(row["sandbox_id"]),
                kind="task.reconnect",
                payload={"task_id": str(row["id"]), "environment_id": environment_id},
            )
            queued += 1
        return queued

    async def cas_task(
        self, task_id: str, *, expected_version: int, **fields: Any
    ) -> int:
        """比较交换更新 Task 的若干列；返回新 state_version。"""
        if "budget" in fields:
            await self.lock_budget(task_id)
        json_cols = {
            "budget",
            "acceptance_contract",
            "execution_policy",
            "rejection",
            "original_input",
        }
        sets = ", ".join(
            f"{k} = cast(:{k} as jsonb)" if k in json_cols else f"{k} = :{k}"
            for k in fields
        )
        params = {
            k: (_j(v) if k in json_cols and v is not None else v)
            for k, v in fields.items()
        }
        params.update({"id": task_id, "v": expected_version})
        r = await self.session.execute(
            text(
                f"update workbench_tasks set {sets}, state_version = state_version + 1, updated_at = now() where id = :id and state_version = :v returning state_version"
            ),
            params,
        )
        v = r.scalar_one_or_none()
        if v is None:
            raise StaleStateVersion("task changed concurrently", task_id=task_id)
        if "state" in fields:
            await self.update_method_call_state(task_id, fields["state"])
        if fields.get("active_attempt_id"):
            await self.project_method_attempt(str(fields["active_attempt_id"]))
        return int(v)

    async def settle_task_budget(
        self, task_id: str, *, expected_version: int, budget: dict[str, Any]
    ) -> None:
        """Settle a bill without changing the time or subject of the last workflow action."""
        await self.lock_budget(task_id)
        result = await self.session.execute(
            text("""UPDATE workbench_tasks
                    SET budget = CAST(:budget AS jsonb), state_version = state_version + 1
                    WHERE id = :task AND state_version = :version
                    RETURNING active_interaction_id"""),
            {"task": task_id, "budget": _j(budget), "version": expected_version},
        )
        row = result.one_or_none()
        if row is None:
            raise StaleStateVersion("task changed concurrently", task_id=task_id)
        if row.active_interaction_id is not None:
            await self.session.execute(
                text("""UPDATE workbench_interactions
                        SET target_state_version = :next_version
                        WHERE task_id = :task AND status = 'pending'
                          AND target_state_version = :previous_version"""),
                {
                    "task": task_id,
                    "previous_version": expected_version,
                    "next_version": expected_version + 1,
                },
            )

    # ---------- attempts ----------
    async def insert_attempt(self, attempt: dict[str, Any]) -> None:
        json_cols = {
            "input_artifact_versions",
            "turn_ids",
            "budget_allocated",
            "budget_consumed",
            "output_artifacts",
            "refs",
        }
        cols = list(attempt.keys())
        values = ", ".join(
            f"cast(:{c} as jsonb)" if c in json_cols else f":{c}" for c in cols
        )
        params = {c: (_j(attempt[c]) if c in json_cols else attempt[c]) for c in cols}
        await self.session.execute(
            text(
                f"insert into workbench_attempts ({', '.join(cols)}) values ({values})"
            ),
            params,
        )

    async def get_attempt(
        self, attempt_id: str, *, for_update: bool = False
    ) -> dict[str, Any]:
        r = await self.session.execute(
            text(
                "select * from workbench_attempts where id = :id"
                + (" for update" if for_update else "")
            ),
            {"id": attempt_id},
        )
        row = r.mappings().first()
        if row is None:
            raise NotFound("attempt not found", attempt_id=attempt_id)
        return dict(row)

    async def update_attempt(self, attempt_id: str, **fields: Any) -> None:
        json_cols = {
            "input_artifact_versions",
            "turn_ids",
            "budget_allocated",
            "budget_consumed",
            "output_artifacts",
            "refs",
        }
        sets = ", ".join(
            f"{k} = cast(:{k} as jsonb)" if k in json_cols else f"{k} = :{k}"
            for k in fields
        )
        params = {k: (_j(v) if k in json_cols else v) for k, v in fields.items()}
        params["id"] = attempt_id
        await self.session.execute(
            text(
                f"update workbench_attempts set {sets}, updated_at = now() where id = :id"
            ),
            params,
        )
        if (fields.get("refs") or {}).get("instruction_usage"):
            await capture(self.session, attempt_id)
        if "status" in fields:
            await self.project_method_attempt(attempt_id)

    async def list_attempts(self, task_id: str) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                "select * from workbench_attempts where task_id = :t order by created_at"
            ),
            {"t": task_id},
        )
        return [dict(m) for m in r.mappings().all()]
