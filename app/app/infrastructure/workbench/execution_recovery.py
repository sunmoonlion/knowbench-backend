from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.workbench import collaboration_runtime
from app.domain.workbench.scheduling import LOOKUP_PROFILE
from app.domain.workbench.states import TURN_HOLD_SECONDS
from app.infrastructure.workbench.action_projection import (
    INSTRUCTION_CLEANUP,
)
from app.infrastructure.workbench.command_scope import (
    _DISPATCH_HOLD,
    _OCCUPYING,
    _SESSION_ROUTE,
)
from app.infrastructure.workbench.transaction_support import _j


class ExecutionRecovery:
    session: AsyncSession
    lock_capability_sandbox_scope: Callable[..., Awaitable[None]]

    async def expire_pending_tool_approvals(
        self, *, sandbox_id: str, reason: str
    ) -> list[dict[str, Any]]:
        """接管一个沙箱时：上一个 runner 手里未决的工具审批作废（app-server 那边的请求已随连接消失，Codex 会重发）。"""
        await self.lock_capability_sandbox_scope(sandbox_id)
        r = await self.session.execute(
            text(
                """update workbench_interactions i set status = 'expired', response = cast(:resp as jsonb), consumed_at = now()
                   from workbench_sessions s
                   where i.session_id = s.id and s.sandbox_id = :sb and i.kind = 'tool_approval' and i.status = 'pending'
                     and not exists (select 1 from workbench_tasks t where t.id=i.task_id
                       and (t.pack_source IN ('formal-test','formal-expert')
                         or t.pack_snapshot->>'runtime_contract'='knowlab/formal-method-execution/v1'))
                   returning i.id, i.session_id, i.task_id"""
            ),
            {"sb": sandbox_id, "resp": _j({"expired": reason})},
        )
        return [
            {
                "id": str(m["id"]),
                "session_id": str(m["session_id"]),
                "task_id": str(m["task_id"]) if m["task_id"] else None,
            }
            for m in r.mappings().all()
        ]

    async def claim_instruction_cleanup(self, sandbox_ids):
        rows = await self.session.execute(
            text(f"""
            with due as (
                select a.id, t.owner_actor_id from workbench_attempts a
                join workbench_tasks t on t.id=a.task_id
                join workbench_sessions s on s.id=t.session_id
                where s.sandbox_id::text = any(:sbs)
                  and s.agent_target=any(:targets)
                  and {INSTRUCTION_CLEANUP}
                  and coalesce((a.refs->'instruction_unit'->>'retry_after')::bigint, 0) <= extract(epoch from now())
                order by coalesce((a.refs->'instruction_unit'->>'retry_after')::bigint, 0), a.id
                limit 16 for update of a skip locked
            ) update workbench_attempts a set refs=jsonb_set(a.refs,'{{instruction_unit,retry_after}}',
                      to_jsonb(extract(epoch from now())::bigint + 15))
              from due where a.id=due.id returning due.owner_actor_id, a.task_id, a.id"""),
            {
                "sbs": list(sandbox_ids),
                "targets": list(collaboration_runtime.runtime.targets),
            },
        )
        return [
            (str(owner), str(task), str(attempt)) for owner, task, attempt in rows.all()
        ]

    async def unsettled_tasks(self, sandbox_ids: list[str]) -> list[dict[str, Any]]:
        if not sandbox_ids:
            return []
        r = await self.session.execute(
            text(
                f"""select t.id, t.session_id, s.sandbox_id, t.state, t.state_version, t.thread_id,
                          t.active_attempt_id, t.cancel_requested_at,
                          i.prompt->'subject'->>'request_id' as request_id,
                          exists(select 1 from workbench_commands c
                                 where c.kind = 'task.drive' and (c.status in ('pending', 'claimed') or {_DISPATCH_HOLD})
                                   and c.agent_target=s.agent_target and c.session_id=s.id and c.sandbox_id=s.sandbox_id
                                   and c.payload->>'task_id' = t.id::text) as drive_queued
                   from workbench_tasks t join workbench_sessions s on s.id = t.session_id
                   left join workbench_interactions i on i.id = t.active_interaction_id
                   left join workbench_attempts a on a.id = t.active_attempt_id
                   where s.sandbox_id::text = any(:sbs)
                     and s.agent_target=any(:targets) and t.owner_actor_id=s.owner_actor_id
                     and {_SESSION_ROUTE}
                     and t.paused_at is null and (t.state in ('VALIDATING', 'QUEUED', 'RUNNING')
                          or (t.state = 'RECEIVED'
                              and coalesce(t.original_input->'client_context'->>'queued_behind', '') = '')
                          or (t.state = 'WAITING' and (
                              coalesce(i.prompt->'subject'->>'request_id', '') <> ''
                              or coalesce(i.prompt->'subject'->>'capability_call_id', '') <> ''
                              or (a.status in ('CREATED', 'RUNNING', 'SUSPENDED')
                                  and a.refs ? 'permission_revocation'))))
                   order by t.created_at"""
            ),
            {
                "sbs": list(sandbox_ids),
                "targets": list(collaboration_runtime.runtime.targets),
            },
        )
        return [
            {
                **dict(m),
                "id": str(m["id"]),
                "session_id": str(m["session_id"]),
                "sandbox_id": str(m["sandbox_id"]),
                "active_attempt_id": (
                    str(m["active_attempt_id"]) if m["active_attempt_id"] else None
                ),
            }
            for m in r.mappings().all()
        ]

    async def projects_with_stalled_queue(self) -> list[str]:
        r = await self.session.execute(
            text(
                f"""select distinct q.project_id from workbench_tasks q
                   where q.project_id is not null and q.state = 'RECEIVED' and q.paused_at is null
                     and coalesce(q.original_input->'client_context'->>'queued_behind', '') <> ''
                     and not exists (
                       select 1 from workbench_tasks a where a.project_id = q.project_id
                       and (a.profile_id = :lookup_profile) = (q.profile_id = :lookup_profile)
                       and {_OCCUPYING})"""
            ),
            {"hold": TURN_HOLD_SECONDS, "lookup_profile": LOOKUP_PROFILE},
        )
        return [str(x[0]) for x in r.all()]

    async def expired_turn_holds(self) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                """select id, project_id, original_input->'client_context'->'turn_open' as hold
                   from workbench_tasks
                   where state in ('SUCCEEDED', 'REJECTED', 'FAILED', 'CANCELLED')
                     and original_input->'client_context'->'turn_open' is not null
                     and (original_input->'client_context'->'turn_open'->>'since')::timestamptz
                         <= now() - make_interval(secs => :hold)"""
            ),
            {"hold": TURN_HOLD_SECONDS},
        )
        return [
            {"id": str(m["id"]), "project_id": str(m["project_id"]), "hold": m["hold"]}
            for m in r.mappings().all()
        ]
