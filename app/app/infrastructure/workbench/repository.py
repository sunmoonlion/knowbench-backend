"""工作台仓储。与旧 AgentRepository 平行；不共用 agent_* 表。

约定：
- 每个公开方法要么在调用方的 transaction() 里跑，要么自己 @atomic；
- 事件游标按会话用咨询锁串行分配（与 session_events 同法）；
- 状态改动一律 compare-and-swap（where state_version = :expected），失败抛 StaleStateVersion；
- 不在这里判断业务合法性（转换表在 domain），这里只保证原子性。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from functools import wraps
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy import text as sa_text
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.application.dto.outbox import OutboxEvent
from app.application.ports.workbench import COMMAND_BATCH, ActivityPage
from app.application.workbench import collaboration_runtime
from app.domain.workbench.ai_roles import INTERACTOR
from app.domain.workbench.collaboration_rules import CollaborationRules
from app.domain.workbench.errors import (
    IdempotencyConflict,
    KnowbotTestConflict,
    MachineStillConnected,
    NotFound,
    ProjectBusy,
    ProjectExists,
    RelayIdentityBusy,
    StaleStateVersion,
    TestCleanupPending,
    TestManagedInKnowlab,
)
from app.domain.workbench.projects import (
    CODEX_VERSION,
    HANDS_ON,
    is_windows_root,
    project_dir,
)
from app.domain.workbench.scheduling import LOOKUP_PROFILE, ProjectLane
from app.domain.workbench.states import TURN_HOLD_SECONDS
from app.domain.workbench.tokens import token_hash
from app.infrastructure.repositories.outbox import SqlOutboxRepository
from app.infrastructure.workbench.authorization_repository import (
    AuthorizationRepositoryMixin,
)
from app.infrastructure.workbench.call_repository import CallRepositoryMixin
from app.infrastructure.workbench.capability_repository import (
    INSTRUCTION_CLEANUP,
    CapabilityRepositoryMixin,
)
from app.infrastructure.workbench.collaboration_rules import active_rules
from app.infrastructure.workbench.commission_budget import CommissionBudgets
from app.infrastructure.workbench.expert_continuity import (
    ExpertContinuityRepositoryMixin,
)
from app.infrastructure.workbench.formal_method_repository import (
    FormalMethodRepositoryMixin,
)
from app.infrastructure.workbench.model_connections import (
    ModelConnections,
    lock_model_identity,
)
from app.infrastructure.workbench.operation_needs import OperationNeedRepository
from app.infrastructure.workbench.resource_grants import ResourceGrantsRepository
from app.infrastructure.workbench.resource_handoffs import ResourceHandoffRepository
from app.infrastructure.workbench.resource_history import ResourceHistoryRepository
from app.infrastructure.workbench.resource_returns import ResourceReturnRepository
from app.infrastructure.workbench.script_holds import ScriptHolds, outcome, request_hold
from app.infrastructure.workbench.usage_outbox import capture

# Recover only the historical planner/confirmation race: a confirmed supply
# phase was marked ready while its task still waits for data. Never revive a
# terminal task or infer confirmation from a pending proposal.
_SUPPLY_WAITING = """(
    r.status = 'waiting' or (
        r.status = 'ready' and t.state = 'WAITING' and t.waiting_reason = 'DATA'
        and r.demand_id is not null and r.confirmation_id is not null
        and r.next_check_at is not null
        and exists (
            select 1 from jsonb_array_elements(coalesce(r.detail->'requests', '[]'::jsonb)) req
            where req->>'status' = 'supplying'
              and coalesce(r.detail->'phase'->'requests', '[]'::jsonb) ? (req->>'id')
        )
    )
)"""


def atomic(method):
    @wraps(method)
    async def wrapped(self, *args, **kwargs):
        async with self.transaction():
            return await method(self, *args, **kwargs)

    return wrapped


# 孵化一轮的两列 JSON：knowlab 交来的请求、合契约的交回物
INCUBATION_JSON = frozenset({"request", "handback"})


# For historical collisions keep every row, but never infer a recipient
# from result order. Membership in a project gives a chat no device scope.
_SESSION_ROUTE = """
    s.owner_actor_id=(SELECT host.owner_actor_id FROM workbench_sandboxes host
                      WHERE host.id=s.sandbox_id)
    AND (
        (s.kind='chat' AND (s.project_id IS NULL OR EXISTS (
            SELECT 1 FROM workbench_projects p
            WHERE p.id=s.project_id AND p.owner_actor_id=s.owner_actor_id
        ))) OR (s.kind IN ('work','expert') AND EXISTS (
            SELECT 1 FROM workbench_projects p
            JOIN workbench_environments device ON device.id=p.environment_id
            WHERE p.id=s.project_id AND p.owner_actor_id=s.owner_actor_id
              AND device.id=s.environment_id AND device.owner_actor_id=s.owner_actor_id
        ))
    )
    AND (s.thread_id IS NULL OR (
        length(btrim(s.thread_id))>0 AND NOT EXISTS (
            SELECT 1 FROM workbench_sessions other
            WHERE other.thread_id=s.thread_id AND other.id<>s.id
        )
    ))
"""

# A rolling or removed sandbox may still have a live socket. Keep receipt
# attribution independent of readiness, but never route new work to it.
_READY_HOST = (
    "(host.status='ready' OR (NOT host.provisioned AND host.status='registered'))"
)

# A user turn is executable only with the exact request and event accepted
# alongside this command. Do not infer ownership from the text or request id.
_COMMAND_ROUTE = (
    _SESSION_ROUTE
    + f"""
    AND EXISTS (SELECT 1 FROM workbench_sandboxes host WHERE host.id=s.sandbox_id AND {_READY_HOST})
    """
    + """
    AND NOT (c.payload ?| cast(:target_fields as text[]))
    AND NOT (coalesce(c.payload->'agent_dispatch','{}'::jsonb) ?| cast(:target_fields as text[]))
    AND (c.kind <> 'turn.start' OR (
        c.payload->'agent_dispatch'->>'definition_id'=c.agent_target
        AND length(c.payload->'agent_dispatch'->>'definition_version')>0
        AND c.payload#>>'{agent_dispatch,platform_budget,scene}'=s.kind
        AND c.payload#>>'{agent_dispatch,platform_budget,currency}'='CNY'
        AND (c.dispatch_state <> 'ready' OR (c.dispatched_at IS NULL AND NOT EXISTS (
            SELECT 1 FROM workbench_session_events ack
            WHERE ack.session_id=c.session_id AND ack.event_type='turn/accepted'
              AND (ack.payload->>'command_id'=c.id::text
                   OR ack.payload->>'request_id'=c.payload->>'request_id')
        )))
        AND EXISTS (
            SELECT 1 FROM workbench_turn_requests req
            JOIN workbench_session_events original ON original.session_id=req.session_id
                AND original.cursor=req.cursor AND original.event_type='turn/requested'
            WHERE req.command_id=c.id AND req.owner_actor_id=s.owner_actor_id
                AND req.session_id=c.session_id AND req.request_id=c.payload->>'request_id'
                AND original.payload->>'command_id'=c.id::text
                AND original.payload->>'request_id'=req.request_id
                AND original.payload->>'by'='user' AND c.payload->>'by'='user'
                AND original.payload->'agent_dispatch'=c.payload->'agent_dispatch'
                AND original.payload->>'text'=c.payload->>'text'
                AND original.payload->>'operation_need' IS NOT DISTINCT FROM c.payload->>'operation_need'
        )
    ))
"""
)


# A worker without the accepted definition or role must not acquire the
# sandbox on this turn's behalf or convert a local hold into a sent command.
_TURN_SUPPORTED = """
    (c.kind <> 'turn.start' OR (
        c.payload->'agent_dispatch' @> cast(:turn_duty as jsonb)
        AND jsonb_typeof(c.payload->'agent_dispatch'->'definition_version')='string'
        AND jsonb_exists(cast(:turn_versions as jsonb)->c.agent_target,
            c.payload->'agent_dispatch'->>'definition_version')
    ))
"""


def _thread_fields(alias: str) -> tuple[str, ...]:
    p = f"{alias}.payload"
    return (
        f"{p}->>'thread_id'",
        f"{p}->>'threadId'",
        f"{p}->'turn'->>'threadId'",
        f"{p}->'thread'->>'id'",
        f"{p}->'item'->>'threadId'",
    )


def _event_thread(alias: str) -> str:
    return f"coalesce({','.join(_thread_fields(alias))})"


def _possibly_same_thread(alias: str, thread: str) -> str:
    # Only a distinct, explicit thread can rule out a competing receipt.
    return f"({_event_thread(alias)} IS NULL OR {thread} IN ({','.join(_thread_fields(alias))}))"


def _same_turn(alias: str, thread: str, turn: str) -> str:
    # Host events use camelCase. Acceptance records carry the thread selected
    # by the runner. Never accept a contradictory echo on the same event.
    p = f"{alias}.payload"
    consistent = " AND ".join(
        f"({field} IS NULL OR {field} IS NOT DISTINCT FROM {thread})"
        for field in _thread_fields(alias)
    )
    return f"""(
        {_event_thread(alias)} IS NOT DISTINCT FROM {thread}
        AND {consistent}
        AND coalesce({p}->'turn'->>'id', {p}->>'turnId')={turn}
        AND coalesce({p}->>'turnId',{turn})={turn}
    )"""


def _route_parameters() -> dict:
    return {
        "target_fields": list(collaboration_runtime.TARGET_FIELDS),
        "hands_on": list(HANDS_ON),
        "hold": TURN_HOLD_SECONDS,
        "lookup_profile": LOOKUP_PROFILE,
        "turn_versions": _j(collaboration_runtime.runtime.turn_versions()),
        "turn_duty": _j(
            {
                "ai_role": INTERACTOR.id,
                "role_version": INTERACTOR.version,
                "human_role": "session_owner",
            }
        ),
    }


def _j(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


def _session_view(row: Any) -> dict[str, Any]:
    # Pre-0078 chats may still carry the directory copied by project attachment.
    # Keep the original record for history. Membership grants no file scope.
    result = dict(row)
    if result["kind"] == "chat":
        result.update(environment_id=None, project_root=None)
    return result


def _event(row: Any) -> dict[str, Any]:
    d = dict(row)
    for k in ("id", "session_id", "task_id", "attempt_id"):
        if d.get(k) is not None:
            d[k] = str(d[k])
    return d


_DISPATCH_HOLD = """(dispatch_state='check' AND
 (status IN ('pending','claimed') OR dispatched_at IS NOT NULL))"""

# 占着项目的委托（同一项目一次一位，0017）：没结束的（排在别人后面的不算），以及刚结束、
# Codex 里那一轮还没确认停下的（`turn_open`，最多 TURN_HOLD_SECONDS；SDD 0034 §三.1）。
# 提交、取消、放行、对账都按这一条判，别的地方不另写
_OCCUPYING = """(
    (a.state not in ('SUCCEEDED', 'REJECTED', 'FAILED', 'CANCELLED')
     and not (a.state = 'RECEIVED'
              and coalesce(a.original_input->'client_context'->>'queued_behind', '') <> ''))
    or (a.state in ('SUCCEEDED', 'REJECTED', 'FAILED', 'CANCELLED')
        and a.original_input->'client_context'->'turn_open' is not null
        and (a.original_input->'client_context'->'turn_open'->>'since')::timestamptz
            > now() - make_interval(secs => :hold)))"""


def _retired_task(alias: str) -> str:
    return f"""(({alias}.profile_id = 'FIND_EXPERT' and coalesce({alias}.profile_version,'1') in ('1','2','3','4'))
        or (coalesce({alias}.pack_source,'') in ('knowlab-test','knowmart')
            and not jsonb_exists(coalesce({alias}.pack_snapshot, '{{}}'::jsonb), 'runtime_contract')))"""


def _retired_session(alias: str) -> str:
    return f"""(exists (select 1 from workbench_tasks rt where rt.session_id={alias}.id and {_retired_task("rt")})
        and not exists (select 1 from workbench_tasks ct where ct.session_id={alias}.id and not {_retired_task("ct")}))"""


def _visible_session_entry(alias: str) -> str:
    # In a mixed thread old runtime frames may carry no task id. Only attributed
    # current entries can be disclosed there. Untouched threads retain all frames.
    return f"""(not exists (select 1 from workbench_tasks rt where rt.session_id={alias}.session_id and {_retired_task("rt")})
        or exists (select 1 from workbench_tasks ct where ct.id={alias}.task_id and not {_retired_task("ct")}))"""


def _trial_scope(session: str, project: str) -> str:
    # A missing origin cannot turn an actual trial into a personal conversation.
    return f"""(exists (select from workbench_test_cases bound where bound.session_id={session})
        or exists (select from workbench_projects trial where trial.id={project} and trial.purpose='knowlab-test'))"""


def _trial_task(alias: str) -> str:
    return f"""(coalesce({alias}.pack_source, '') in ('knowlab-test', 'formal-test')
        or {_trial_scope(alias + ".session_id", alias + ".project_id")}
        or exists(select from workbench_test_cases bound where bound.task_id={alias}.id))"""


def _test_task(alias: str) -> str:
    return f"({_trial_task(alias)} or {_retired_task(alias)} or {alias}.pack_source='service-answer')"


def _trial_session(alias: str) -> str:
    return f"""(coalesce({alias}.origin, '')='knowlab-test'
        or {_trial_scope(alias + ".id", alias + ".project_id")})"""


def _test_session(alias: str) -> str:
    return f"({_trial_session(alias)} or {_retired_session(alias)} or {alias}.origin is not distinct from 'service-answer')"


# Match the execution lane used by SessionService at submission. A task
# admitted while a turn is queued must also stop the later worker claim.
# Same-session wheel violations are terminal refusals in Runner.handle
# before it connects. Leaving them pending would run them after handback.
_PROJECT_HOLDER = f"""
    FROM workbench_tasks a
    WHERE c.kind='turn.start' AND s.kind=ANY(:hands_on)
      AND a.project_id=s.project_id AND a.session_id<>s.id
      AND a.profile_id<>:lookup_profile AND {_OCCUPYING}
"""
_EXECUTABLE = f"""({_COMMAND_ROUTE}) AND {_TURN_SUPPORTED}
    AND NOT EXISTS (SELECT 1 {_PROJECT_HOLDER})
    AND (c.kind<>'turn.start' OR s.archived_at IS NULL)"""


# Only new local work needs the currently connected Link and root. Reading
# the original sandbox history and stopping a turn must survive a disconnect.
_DEVICE_AVAILABLE = """
    (s.kind <> ALL(:hands_on) OR EXISTS (
        SELECT 1 FROM workbench_projects p
        JOIN workbench_environments device ON device.id=p.environment_id
        WHERE p.id=s.project_id AND p.owner_actor_id=s.owner_actor_id
          AND device.id=s.environment_id AND device.owner_actor_id=s.owner_actor_id
          AND device.status='online' AND length(btrim(device.device_id))>0
          AND jsonb_typeof(device.roots)='array' AND jsonb_exists(device.roots,p.workspace_root)
    ))
"""
_DISPATCHABLE = f"""({_EXECUTABLE})
    AND (c.kind NOT IN ('turn.start','session.start_thread') OR {_DEVICE_AVAILABLE})
    AND (c.kind NOT IN ('task.drive','task.reconnect','approval.respond')
      OR EXISTS (
        SELECT FROM workbench_tasks controlled
        WHERE controlled.session_id=c.session_id AND controlled.owner_actor_id=s.owner_actor_id
          AND controlled.id::text=c.payload->>'task_id'
          AND c.payload->'control_revision'=to_jsonb(controlled.control_revision)
          AND controlled.paused_at IS NULL AND controlled.cancel_requested_at IS NULL
          AND (c.kind<>'approval.respond' OR EXISTS (
              SELECT FROM workbench_interactions reply
              WHERE reply.id::text=c.payload->>'interaction_id'
                AND reply.task_id=controlled.id AND reply.session_id=c.session_id)))
      OR (c.kind='approval.respond' AND NOT jsonb_exists(c.payload,'task_id') AND EXISTS (
          SELECT FROM workbench_interactions reply WHERE reply.id::text=c.payload->>'interaction_id'
            AND reply.session_id=c.session_id AND reply.task_id IS NULL)))"""


# Re-read the exact native thread only for an unresolved *sent* claim.
# The old delivery outcome stays on its claim. Reading history grants no
# authority to send another model turn, interrupt or approve anything.
_LOOKUP_SOURCE = """
    FROM workbench_turn_claims h
    JOIN workbench_commands c ON c.id=h.command_id AND c.session_id=h.session_id
        AND c.agent_target=h.agent_target AND c.sandbox_id=h.sandbox_id
        AND c.lease_generation=h.generation AND c.claimed_at=h.claimed_at
        AND c.dispatched_at=h.dispatch_started_at
    JOIN workbench_turn_requests r ON r.command_id=h.command_id AND r.session_id=h.session_id
        AND r.owner_actor_id=h.owner_actor_id AND r.request_id=h.request_id
    JOIN workbench_sessions s ON s.id=r.session_id AND s.owner_actor_id=r.owner_actor_id
        AND s.agent_target=c.agent_target AND s.sandbox_id=c.sandbox_id
    JOIN workbench_sandboxes b ON b.id=c.sandbox_id AND b.owner_actor_id=s.owner_actor_id
    JOIN workbench_session_events submitted ON submitted.session_id=s.id AND submitted.cursor=r.cursor
        AND submitted.event_type='turn/requested' AND submitted.payload->>'command_id'=c.id::text
        AND submitted.payload->>'request_id'=r.request_id AND submitted.payload->>'by'='user'
        AND submitted.payload->'agent_dispatch'=c.payload->'agent_dispatch'
        AND submitted.payload->>'text'=c.payload->>'text'
"""

_LOOKUP_BOUND = f"""
    h.outcome='check' AND h.native_binding IS NOT NULL AND h.recovered_at IS NULL
    AND c.status='failed' AND c.kind='turn.start' AND c.dispatch_state='check'
    AND c.capability_scope IS NOT DISTINCT FROM (h.native_binding->>'capability_scope')
    AND h.request_id=c.payload->>'request_id' AND NOT (c.payload ? 'operation_need')
    AND NOT EXISTS (
        SELECT FROM workbench_operation_needs n WHERE n.owner_actor_id=h.owner_actor_id
            AND n.session_id=s.id AND n.request_id=h.request_id
    )
    AND NOT EXISTS (
        SELECT 1 FROM workbench_interactions i WHERE i.session_id=s.id AND i.status='pending'
    )
    AND b.status IN ('registered','ready') AND b.codex_version=:native_version
    AND s.wheel='user' AND s.active_task_id IS NULL AND s.kind IN ('chat','work')
    AND s.thread_id=h.native_binding->>'thread_id' AND s.state_version=r.session_revision
    AND s.project_id IS NOT DISTINCT FROM r.project_id AND s.kind=r.kind
    AND c.agent_target=ANY(:targets) AND {_EXECUTABLE}
    AND NOT EXISTS (
        SELECT 1 FROM workbench_session_events e
        WHERE e.session_id=s.id AND e.cursor > r.cursor
          AND e.event_type IN ('turn/requested','turn/accepted','turn/cancelled')
    )
"""
_LOOKUP_DUE = f"""{_LOOKUP_BOUND} AND h.lookup_attempts<3
    AND (h.lookup_after IS NULL OR h.lookup_after<=clock_timestamp())"""


def _lookup_parameters() -> dict:
    return {
        **_route_parameters(),
        "targets": list(collaboration_runtime.runtime.targets),
        "native_version": CODEX_VERSION,
    }


def _owner_wait(alias: str, browser: bool) -> str:
    """Resolve the recipient and the original session, task and attempt together."""
    visibility = (
        f"and not {_test_session('ws')} and {_visible_session_entry(alias)}"
        if browser
        else ""
    )
    # A review can refer to a completed step. Only a live native turn has
    # to retain that step as its active attempt while waiting for the reply.
    current = (
        f"""and ({alias}.status<>'pending' or (
        {alias}.kind='resource_permission' and {alias}.target_state_version is null
        and wt.state in ('RECEIVED','QUEUED','RUNNING','WAITING')
        and wt.cancel_requested_at is null and ws.archived_at is null and ws.active_task_id=wt.id
        and ws.wheel<>'user'
        and ({alias}.prompt->'subject'->>'snapshot') is not distinct from wt.pack_digest
        and ({alias}.prompt->'subject'->>'plan') is not distinct from wt.accepted_plan_version::text
        and ({alias}.prompt->'subject'->>'step_index')::int >= wt.current_step
    ) or (
        wt.state='WAITING' and (wt.state_version={alias}.target_state_version or
            ({alias}.target_state_version is null and wt.active_interaction_id={alias}.id))
        and ({alias}.attempt_id is null or {alias}.attempt_id=wt.active_attempt_id
             or (wt.active_interaction_id={alias}.id
                 and {alias}.prompt->'subject'->>'request_id' is null))
    ))"""
        if browser
        else ""
    )
    return f"""{alias}.audience = 'owner' and exists (
        select 1 from workbench_sessions ws
        where ws.id={alias}.session_id {visibility}
          and (ws.project_id is null or exists (
              select 1 from workbench_projects wp where wp.id=ws.project_id
                and wp.owner_actor_id=ws.owner_actor_id))
          and ({alias}.task_id is null or exists (
              select 1 from workbench_tasks wt where wt.id={alias}.task_id
                and wt.session_id=ws.id and wt.owner_actor_id=ws.owner_actor_id
                and wt.project_id is not distinct from ws.project_id {current}
                {("and not " + _test_task("wt")) if browser else ""}))
          and ({alias}.attempt_id is null or exists (
              select 1 from workbench_attempts wa
              where wa.id={alias}.attempt_id and wa.task_id={alias}.task_id
                and wa.session_id=ws.id))
    )"""


# Readable at its original step even when it cannot currently be answered.
_ACTIONABLE = """(i.kind IN ('question','resource_permission') OR (i.kind='input' AND coalesce(i.prompt->'options','[]'::jsonb)='[]'::jsonb) OR NOT EXISTS (
    SELECT FROM workbench_tasks paused WHERE paused.id=i.task_id AND paused.paused_at IS NOT NULL))"""


def _task_projection(browser: bool) -> str:
    if not browser:
        return "t.*"
    # The stored pointer is for reconciliation, including requests addressed to
    # a service. In browser views select only a current request for this owner.
    return f"""t.*, case when t.state='WAITING' then (
        select i.id from workbench_interactions i
        where i.task_id=t.id and i.session_id=t.session_id and i.status='pending'
          and (i.kind<>'resource_permission' or i.target_state_version is not null)
          and (i.expires_at is null or i.expires_at>statement_timestamp())
          and {_owner_wait("i", True)}
        order by (not {_ACTIONABLE}), i.expires_at nulls last, i.created_at, i.id limit 1
    ) end as visible_interaction_id"""


def _task_row(record: Any) -> dict[str, Any]:
    row = dict(record)
    if "visible_interaction_id" in row:
        row["active_interaction_id"] = row.pop("visible_interaction_id")
    return row


def _visible_delegation(alias: str) -> str:
    # A source can be an unbound chat. Its event cannot grant access to the
    # separate task after a project or session leaves the owner's scope.
    return f"""exists (
        select 1 from workbench_sessions src
        join workbench_tasks mt on mt.owner_actor_id=src.owner_actor_id
        join workbench_sessions ms on ms.id=mt.session_id and ms.owner_actor_id=src.owner_actor_id
        join workbench_projects mp on mp.id=mt.project_id and mp.owner_actor_id=src.owner_actor_id
        where src.id={alias}.session_id and mt.id::text={alias}.payload->>'match_task_id'
          and mt.project_id::text={alias}.payload->>'project_id' and ms.project_id=mt.project_id
          and ms.kind='expert' and mt.profile_id='FIND_EXPERT'
          and mt.original_input->'input'->>'source_session'=src.id::text
          and not {_test_task("mt")} and not {_test_session("ms")} and mp.purpose<>'knowlab-test'
    )"""


def _visible_browser_event() -> str:
    # The opening event carries the reply token. Guard the stream and replay
    # with the same recipient rule as the list, drill-down and decision.
    return f"""{_visible_session_entry("e")}
        and e.event_type not in ('method/delegationAssigned', 'method/delegationReceipt',
                                 'method/delegationDisposition', 'method/delegationLateReceipt')
        and (e.event_type<>'expert/delegation' or {_visible_delegation("e")})
        and (e.event_type not like 'interaction/%' or exists (
            select 1 from workbench_interactions wi
            where wi.session_id=e.session_id and wi.id::text=e.payload->>'interaction_id'
              and {_owner_wait("wi", True)}
        ))"""


def _business_activity(browser_view: bool) -> str:
    # Evaluate historical and new events under today's visibility. A read,
    # thread setup, token report or retry heartbeat must never advance a row.
    visibility = "and " + _visible_browser_event() if browser_view else ""
    return f"""greatest(s.created_at, (select e.created_at
        from workbench_session_events e where e.session_id=s.id
        and e.event_type in (
            'session/created', 'session/project_attached', 'session/kind_changed',
            'turn/requested', 'turn/stop_requested', 'turn/completed',
            'task/received', 'task/state', 'task/cancel_requested',
            'step/deliverable', 'step/accepted', 'step/rejected', 'step/went_back',
            'expert/delegation', 'interaction/opened', 'interaction/consumed',
            'interaction/expired', 'method/permissionsConfirmed', 'method/permissionsRevoked'
        ) {visibility} order by e.created_at desc limit 1))"""


def _activity_query(sql: str, params: dict[str, Any], page: ActivityPage | None):
    sql = f"select * from ({sql}) listing"
    if page and page.before:
        sql += " where (activity_at, id) < (:at, :before_id)"
        params["at"], params["before_id"] = page.before
    sql += " order by activity_at desc, id desc"
    if page:
        sql += " limit :take"
        params["take"] = page.limit + 1
    return text(sql), params


def _activity_row(row: Any) -> dict[str, Any]:
    result = dict(row)
    result["last_active_at"] = result.pop("activity_at")
    return result


_RELEASE_DUE = f"""
    t.id = r.task_id and s.id = t.session_id and t.owner_actor_id=s.owner_actor_id
    and r.resolution_id is not null and r.grant_ref is not null
    and r.grants_released_at is null and r.release_note is distinct from 'ref_invalid'
    and t.state in ('SUCCEEDED', 'REJECTED', 'FAILED', 'CANCELLED')
    and r.status <> 'waiting' and (r.checking_until is null or r.checking_until <= now())
    and not {_test_task("t")} and not {_test_session("s")}
"""


class WorkbenchRepository(
    ScriptHolds,
    CommissionBudgets,
    ModelConnections,
    ResourceHistoryRepository,
    ResourceReturnRepository,
    ResourceHandoffRepository,
    OperationNeedRepository,
    ResourceGrantsRepository,
    ExpertContinuityRepositoryMixin,
    CapabilityRepositoryMixin,
    CallRepositoryMixin,
    AuthorizationRepositoryMixin,
    FormalMethodRepositoryMixin,
):
    def __init__(
        self, session: AsyncSession, *, browser_view: bool = False, operations=()
    ):
        from app.domain.workbench.tool_operations import OperationCatalog

        self.default_catalog = OperationCatalog(operations)
        self.session = session
        self.browser_view = browser_view
        self._depth = 0

    @asynccontextmanager
    async def transaction(self, *, independent: bool = False):
        outer = self._depth == 0
        if independent and not outer:
            raise RuntimeError("This operation must commit before returning")
        self._depth += 1
        try:
            yield
            if outer:
                await self.session.commit()
        except BaseException:
            if outer:
                await self.session.rollback()
            raise
        finally:
            self._depth -= 1

    async def commit(self) -> None:
        await self.session.commit()

    async def flush(self) -> None:
        await self.session.flush()

    # ---------- environments / sandboxes ----------
    async def register_environment(
        self,
        *,
        owner_actor_id: str,
        name: str,
        agent_version: str | None,
        codex_version: str | None,
        roots: list[str],
        ceiling: dict,
        device_id: str | None = None,
        host: str | None = None,
        os: str | None = None,
    ) -> str:
        env_id = str(uuid.uuid4())
        await self.session.execute(
            text("""insert into workbench_environments (id, owner_actor_id, name, agent_version, codex_version, roots, ceiling, status, last_seen_at,
                      device_id, host, os, first_host)
                    values (:id, :owner, :name, :av, :cv, cast(:roots as jsonb), cast(:ceiling as jsonb), 'online', now(), :dev, :host, :os, :host)"""),
            {
                "id": env_id,
                "owner": owner_actor_id,
                "name": name,
                "av": agent_version,
                "cv": codex_version,
                "roots": _j(roots),
                "ceiling": _j(ceiling),
                "dev": device_id,
                "host": host,
                "os": os,
            },
        )
        return env_id

    async def list_environments(self, *, owner_actor_id: str) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                "select * from workbench_environments where owner_actor_id = :o"
                " and status <> 'removed' order by created_at"
            ),
            {"o": owner_actor_id},
        )
        return [dict(m) for m in r.mappings().all()]

    async def get_environment(
        self,
        environment_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
    ) -> dict[str, Any]:
        r = await self.session.execute(
            text(
                "select * from workbench_environments where id = :id"
                + (" and owner_actor_id = :actor" if owner_actor_id else "")
                + (" for update" if for_update else "")
            ),
            {"id": environment_id, "actor": owner_actor_id},
        )
        row = r.mappings().first()
        if row is None or (
            owner_actor_id is not None and str(row["owner_actor_id"]) != owner_actor_id
        ):
            raise NotFound("environment not found", environment_id=environment_id)
        return dict(row)

    async def remove_environment(
        self, environment_id: str, *, owner_actor_id: str
    ) -> None:
        """移除没连着的电脑（账 179）：不删行（会话、项目还引用它），记成 removed、列表里不再出现；
        同一台电脑再连上来会按名字或设备编号认领回去。连着的不许移除。"""
        env = await self.get_environment(
            environment_id, owner_actor_id=owner_actor_id, for_update=True
        )
        if env.get("status") == "removed":
            raise NotFound("environment not found", environment_id=environment_id)
        if env.get("status") == "online":
            raise MachineStillConnected(
                "this computer is connected now", environment_id=environment_id
            )
        await self.session.execute(
            text(
                "update workbench_environments set status = 'removed', updated_at = now()"
                " where id = :id and owner_actor_id = :o"
            ),
            {"id": environment_id, "o": owner_actor_id},
        )

    async def set_environment_status(self, environment_id: str, status: str) -> None:
        await self.session.execute(
            text(
                "update workbench_environments set status = :s, last_seen_at = now(), updated_at = now() where id = :id"
            ),
            {"s": status, "id": environment_id},
        )

    async def report_environment(
        self,
        *,
        owner_actor_id: str,
        name: str,
        agent_version: str | None,
        codex_version: str | None,
        roots: list[str],
        ceiling: dict,
        device_id: str | None = None,
        host: str | None = None,
        os: str | None = None,
    ) -> str:
        row = None
        if device_id:
            r = await self.session.execute(
                text(
                    """select id from workbench_environments where owner_actor_id = :o and device_id = :d
                       limit 1 for update"""
                ),
                {"o": owner_actor_id, "d": device_id},
            )
            row = r.first()
        if row is None:
            # A display name or host is not a device identity. An unnumbered
            # registration can only be upgraded before it has any work attached.
            r = await self.session.execute(
                text(
                    """select id from workbench_environments
                       where owner_actor_id = :o and name = :n and device_id is null
                         and not exists (select 1 from workbench_projects p
                                         where p.environment_id=workbench_environments.id)
                         and not exists (select 1 from workbench_sessions s
                                         where s.environment_id=workbench_environments.id)
                       order by created_at limit 1 for update"""
                ),
                {"o": owner_actor_id, "n": name},
            )
            row = r.first()
            if row is not None:
                # Fresh snapshot after taking the lock, including a project bound
                # by a transaction we just waited for.
                attached = await self.session.scalar(
                    text(
                        """select exists(select 1 from workbench_projects where environment_id=:env)
                               or exists(select 1 from workbench_sessions where environment_id=:env)"""
                    ),
                    {"env": row[0]},
                )
                if attached:
                    row = None
        if row is None:
            return await self.register_environment(
                owner_actor_id=owner_actor_id,
                name=name,
                agent_version=agent_version,
                codex_version=codex_version,
                roots=roots,
                ceiling=ceiling,
                device_id=device_id,
                host=host,
                os=os,
            )
        await self.session.execute(
            text(
                """update workbench_environments set name = :n, agent_version = :av, codex_version = :cv,
                     roots = cast(:roots as jsonb), ceiling = cast(:ceiling as jsonb),
                     device_id = coalesce(:dev, device_id), host = coalesce(:host, host), os = coalesce(:os, os),
                     first_host = coalesce(first_host, :host),
                     status = 'online', last_seen_at = now(), updated_at = now() where id = :id"""
            ),
            {
                "id": row[0],
                "n": name,
                "av": agent_version,
                "cv": codex_version,
                "roots": _j(roots),
                "ceiling": _j(ceiling),
                "dev": device_id,
                "host": host,
                "os": os,
            },
        )
        return str(row[0])

    async def assigned_environment(self, owner_actor_id: str) -> dict[str, Any] | None:
        # 有设备编号的优先；没有编号的（0.5.1 前配的，或会合点还没转编号）也算配给这个账号的那份，
        # 不然「现在的状态」会对在线的电脑说「还没有颁发令牌」（账 178）
        r = await self.session.execute(
            text(
                """select * from workbench_environments where owner_actor_id = :o
                   and status <> 'removed'
                   order by (device_id is not null) desc, last_seen_at desc nulls last, created_at desc
                   limit 1"""
            ),
            {"o": owner_actor_id},
        )
        m = r.mappings().first()
        return dict(m) if m else None

    async def set_environments_offline(
        self, owner_actor_id: str, *, except_id: str | None = None
    ) -> int:
        # last_seen_at 不动：它记的是最后一次在线的时刻
        r = await self.session.execute(
            text(
                """update workbench_environments set status = 'offline', updated_at = now()
                   where owner_actor_id = :o and status = 'online'
                     and (cast(:x as uuid) is null or id <> cast(:x as uuid)) returning id"""
            ),
            {"o": owner_actor_id, "x": except_id},
        )
        return len(r.all())

    async def list_relay_identities(self) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                "select owner_actor_id, relay_user from workbench_relay_identities order by created_at"
            )
        )
        return [dict(m) for m in r.mappings().all()]

    async def register_sandbox(
        self,
        *,
        owner_actor_id: str,
        app_server_url: str,
        token_ref: str,
        codex_version: str | None,
    ) -> str:
        sb_id = str(uuid.uuid4())
        await self.session.execute(
            text("""insert into workbench_sandboxes (id, owner_actor_id, app_server_url, token_ref, codex_version, status, operator_registered)
                    values (:id, :owner, :url, :ref, :cv, 'registered', true)"""),
            {
                "id": sb_id,
                "owner": owner_actor_id,
                "url": app_server_url,
                "ref": token_ref,
                "cv": codex_version,
            },
        )
        return sb_id

    async def get_sandbox(
        self,
        sandbox_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
    ) -> dict[str, Any]:
        r = await self.session.execute(
            text(
                "select * from workbench_sandboxes where id = :id"
                + (" for update" if for_update else "")
            ),
            {"id": sandbox_id},
        )
        row = r.mappings().first()
        if row is None or (
            owner_actor_id is not None and str(row["owner_actor_id"]) != owner_actor_id
        ):
            raise NotFound("sandbox not found", sandbox_id=sandbox_id)
        return dict(row)

    async def list_sandboxes(self, *, owner_actor_id: str) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                "select * from workbench_sandboxes where owner_actor_id = :o order by created_at"
            ),
            {"o": owner_actor_id},
        )
        return [dict(m) for m in r.mappings().all()]

    async def current_sandbox(
        self, owner_actor_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        """这个人现在用的沙箱：按需拉起的优先，其次是最近登记的；回收了的不算。"""
        r = await self.session.execute(
            text(
                """select * from workbench_sandboxes where owner_actor_id = :o and status <> 'deleted' and (provisioned or operator_registered)
                   order by provisioned desc, updated_at desc, created_at desc limit 1"""
                + (" for update" if for_update else "")
            ),
            {"o": owner_actor_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    # ---------- projects ----------
    async def project_for_request(
        self, *, owner_actor_id: str, request_id: str
    ) -> dict[str, Any] | None:
        result = await self.session.execute(
            text("""
            select * from workbench_projects
            where owner_actor_id=:actor and creation_request_id=:request and purpose='user'
        """),
            {"actor": owner_actor_id, "request": request_id},
        )
        record = result.mappings().first()
        return dict(record) if record else None

    async def register_named_project(
        self, *, owner_actor_id: str, title: str, request_id: str, digest: str
    ) -> dict[str, Any]:
        # Concurrent callers wait at the unique key. A replay never renames,
        # restores or touches the original project's last activity.
        values = {
            "actor": owner_actor_id,
            "request": request_id,
            "digest": digest,
            "title": title,
        }
        inserted = await self.session.execute(
            text("""
            insert into workbench_projects
              (owner_actor_id,title,creation_request_id,creation_digest,environment_id,workspace_root,path)
            values (:actor,:title,:request,:digest,null,null,null)
            on conflict (owner_actor_id,creation_request_id) do nothing returning *
        """),
            values,
        )
        record = inserted.mappings().first()
        if record is None:
            previous = await self.project_for_request(
                owner_actor_id=owner_actor_id, request_id=request_id
            )
            if not previous or previous["creation_digest"] != digest:
                raise IdempotencyConflict("project request reused with another title")
            return previous
        return dict(record)

    async def bind_project_directory(
        self,
        project_id: str,
        *,
        owner_actor_id: str,
        environment_id: str,
        workspace_root: str,
        path: str,
    ) -> None:
        result = await self.session.execute(
            text("""
            update workbench_projects set environment_id=:env,workspace_root=:root,path=:path,
                directory_verified_at=clock_timestamp(), updated_at=now()
            where id=:id and owner_actor_id=:actor and archived_at is null and purpose='user'
              and (environment_id is null or
                   (environment_id=:env and workspace_root=:root and path=:path))
            returning id"""),
            {
                "id": project_id,
                "actor": owner_actor_id,
                "env": environment_id,
                "root": workspace_root,
                "path": path,
            },
        )
        if result.scalar_one_or_none() is None:
            raise StaleStateVersion("project directory changed")

    async def create_project(
        self,
        *,
        owner_actor_id: str,
        environment_id: str,
        workspace_root: str,
        path: str,
        title: str,
        purpose: str = "user",
    ) -> str:
        project_id = str(uuid.uuid4())
        try:
            # 保存点：撞上唯一索引时只回退这一句，调用方的事务还能接着用
            async with self.session.begin_nested():
                await self.session.execute(
                    text(
                        """insert into workbench_projects (id, owner_actor_id, environment_id, workspace_root, path, title, purpose)
                           values (:id, :o, :e, :r, :p, :t, :purpose)"""
                    ),
                    {
                        "id": project_id,
                        "o": owner_actor_id,
                        "e": environment_id,
                        "r": workspace_root,
                        "p": path,
                        "t": title,
                        "purpose": purpose,
                    },
                )
        except IntegrityError as exc:
            if "uq_workbench_projects_live_dir" in str(exc.orig):
                raise ProjectExists(
                    "a project already exists for this directory"
                ) from None
            raise
        return project_id

    async def get_project(
        self,
        project_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
    ) -> dict[str, Any]:
        try:
            key = str(uuid.UUID(str(project_id)))
        except ValueError:
            raise NotFound("project not found", project_id=project_id) from None
        sql = "select * from workbench_projects where id = :id" + (
            " for update" if for_update else ""
        )
        row = (await self.session.execute(text(sql), {"id": key})).mappings().first()
        if row is None or (
            owner_actor_id is not None and str(row["owner_actor_id"]) != owner_actor_id
        ):
            raise NotFound("project not found", project_id=project_id)
        if self.browser_view and row["purpose"] == "knowlab-test":
            raise TestManagedInKnowlab("Manage this test in knowlab")
        return dict(row)

    async def find_project(
        self,
        *,
        owner_actor_id: str,
        environment_id: str,
        workspace_root: str,
        path: str,
    ) -> dict[str, Any] | None:
        # Use the full directory so overlapping authorised roots identify the same project.
        # POSIX treats a backslash as a name character; Windows folds separators and case.
        r = await self.session.execute(
            text("""
            select p.* from workbench_projects p
            cross join lateral (select workspace_root ~ '^[A-Za-z]:[/\\\\]'
                or left(workspace_root, 2) = repeat(chr(92), 2) as win) os
            cross join lateral (select case when win then translate(workspace_root, chr(92), '/')
                else workspace_root end as root) normalized
            cross join lateral (select rtrim(root, '/') ||
                case when path = '' then '' else '/' || path end as directory) full_path
            where owner_actor_id=:o and environment_id=:e and archived_at is null
              and (case when win then lower(directory) else directory end)=:directory
            order by created_at, id limit 1
        """),
            {
                "o": owner_actor_id,
                "e": environment_id,
                "directory": (
                    project_dir(workspace_root, path).replace(chr(92), "/").lower()
                    if is_windows_root(workspace_root)
                    else project_dir(workspace_root, path)
                ).rstrip("/"),
            },
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def list_projects(
        self,
        *,
        owner_actor_id: str,
        include_archived: bool = False,
        page: ActivityPage | None = None,
    ) -> list[dict[str, Any]]:
        sql = f"""select p.*, stats.conversations,
                  coalesce(stats.latest, p.created_at) as activity_at
            from workbench_projects p
            cross join lateral (
                select count(*) as conversations, max({_business_activity(self.browser_view)}) as latest
                from workbench_sessions s where s.project_id=p.id
                and s.owner_actor_id=p.owner_actor_id and s.archived_at is null
                {"and not " + _test_session("s") if self.browser_view else ""}
            ) stats where p.owner_actor_id=:o"""
        if self.browser_view:
            sql += " and p.purpose <> 'knowlab-test'"
        if not include_archived:
            sql += " and p.archived_at is null"
        stmt, params = _activity_query(sql, {"o": owner_actor_id}, page)
        rows = await self.session.execute(stmt, params)
        return [_activity_row(row) for row in rows.mappings()]

    async def update_project(
        self,
        project_id: str,
        *,
        title: str | None = None,
        archived: bool | None = None,
    ) -> None:
        try:
            async with self.session.begin_nested():
                if title is not None:
                    await self.session.execute(
                        text(
                            "update workbench_projects set title = :t, updated_at = now() where id = :id"
                        ),
                        {"t": title, "id": project_id},
                    )
                if archived is not None:
                    await self.session.execute(
                        text(
                            "update workbench_projects set archived_at = "
                            + ("now()" if archived else "null")
                            + ", updated_at = now() where id = :id"
                        ),
                        {"id": project_id},
                    )
        except IntegrityError as exc:
            if "uq_workbench_projects_live_dir" in str(exc.orig):
                raise ProjectExists(
                    "another project already uses this directory"
                ) from None
            raise

    # ---------- sessions ----------
    async def create_session(
        self,
        *,
        owner_actor_id: str,
        environment_id: str | None,
        sandbox_id: str,
        project_root: str | None,
        agent_target: str,
        kind: str,
        project_id: str | None = None,
        title: str | None = None,
        origin: str | None = None,
    ) -> str:
        sid = str(uuid.uuid4())
        await self.session.execute(
            text("""insert into workbench_sessions
                        (id, owner_actor_id, environment_id, sandbox_id, project_root,
                         kind, project_id, title, origin, agent_target,native_approval)
                    values (:id, :owner, :env, :sb, :root, :kind, :project, :title,
                            :origin, :agent_target, coalesce((SELECT approval_policy
                               FROM workbench_user_prefs WHERE owner_actor_id=:owner
                               AND approval_policy IN ('untrusted','on-request','never')),'on-request'))"""),
            {
                "id": sid,
                "owner": owner_actor_id,
                "env": environment_id,
                "sb": sandbox_id,
                "root": project_root,
                "agent_target": agent_target,
                "kind": kind,
                "project": project_id,
                "title": title,
                "origin": origin,
            },
        )
        await self.capability_initialize(
            owner_actor_id,
            sid,
            kind if origin in (None, "direct_answer") else "internal",
        )
        return sid

    async def attach_session_project(self, session_id: str, *, project_id: str) -> None:
        await self.session.execute(
            text(
                """update workbench_sessions set project_id = :p, environment_id=null,project_root=null, state_version=state_version+1,
                   last_active_at = now() where id = :id and project_id is null"""
            ),
            {"p": project_id, "id": session_id},
        )

    async def work_change_state(self, session_id: str, *, lock: bool) -> dict[str, Any]:
        # Take the same cursor lock as append_event after locking the conversation.
        if lock:
            await self.session.execute(
                text("select pg_advisory_xact_lock(hashtextextended(:s, 1))"),
                {"s": session_id},
            )
        result = await self.session.execute(
            text(f"""
            select coalesce((select max(cursor) from workbench_session_events where session_id=:s),0) as cursor,
                exists(select 1 from workbench_commands where session_id=:s and (status in ('pending','claimed') OR {
                _DISPATCH_HOLD
            }))
                or exists(select 1 from workbench_interactions where session_id=:s and status='pending')
                or exists(
                    select 1 from workbench_session_events started
                    where started.session_id=:s and started.event_type in ('turn/accepted','turn/started')
                    and not exists (
                        select 1 from workbench_session_events finished
                        where finished.session_id=started.session_id and finished.event_type='turn/completed'
                          and {
                _same_turn(
                    "finished",
                    _event_thread("started"),
                    "coalesce(started.payload->'turn'->>'id',started.payload->>'turnId')",
                )
            }
                    )
                ) as busy
        """),
            {"s": session_id},
        )
        return dict(result.mappings().one())

    async def start_session_work(
        self,
        session_id: str,
        *,
        project_id: str,
        environment_id: str,
        project_root: str,
        expected_revision: int,
    ) -> None:
        changed = await self.session.scalar(
            text("""
            update workbench_sessions set kind='work',project_id=:project,environment_id=:env,project_root=:root,
                state_version=state_version+1,last_active_at=now()
            where id=:sid and kind='chat' and state_version=:revision
                and (project_id is null or project_id=:project) and active_task_id is null
                and wheel='user' and archived_at is null
            returning state_version
        """),
            {
                "sid": session_id,
                "project": project_id,
                "env": environment_id,
                "root": project_root,
                "revision": expected_revision,
            },
        )
        if changed is None:
            raise StaleStateVersion("chat changed before work could start")

    async def set_session_title(self, session_id: str, title: str | None) -> None:
        await self.session.execute(
            text("update workbench_sessions set title = :t where id = :id"),
            {"t": title, "id": session_id},
        )

    async def set_session_title_if_empty(self, session_id: str, title: str) -> None:
        await self.session.execute(
            text(
                "update workbench_sessions set title = :t where id = :id and title is null"
            ),
            {"t": title, "id": session_id},
        )

    async def get_session(
        self,
        session_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
        visible_only: bool = False,
    ) -> dict[str, Any]:
        # Serialize state changes without blocking foreign-key references from
        # event writers holding the cursor advisory lock. Session IDs are stable.
        sql = "select * from workbench_sessions where id = :id" + (
            " for no key update" if for_update else ""
        )
        r = await self.session.execute(text(sql), {"id": session_id})
        row = r.mappings().first()
        if row is None or (
            owner_actor_id is not None and str(row["owner_actor_id"]) != owner_actor_id
        ):
            raise NotFound("session not found", session_id=session_id)
        if self.browser_view or visible_only:
            if row["origin"] == "service-answer":
                raise NotFound("session not found", session_id=session_id)
            retired, trial = (
                await self.session.execute(
                    text(
                        f"select {_retired_session('s')}, {_trial_session('s')} from workbench_sessions s where s.id=:id"
                    ),
                    {"id": session_id},
                )
            ).one()
            if retired:
                raise NotFound("session not found", session_id=session_id)
            if self.browser_view and trial:
                raise TestManagedInKnowlab("Manage this test in knowlab")
        return _session_view(row)

    async def list_sessions(
        self,
        *,
        owner_actor_id: str,
        project_id: str | None = None,
        without_project: bool = False,
        include_archived: bool = False,
        page: ActivityPage | None = None,
    ) -> list[dict[str, Any]]:
        sql = f"""select s.*, {_business_activity(self.browser_view)} as activity_at
               from workbench_sessions s
               left join workbench_projects p on p.id=s.project_id
               where s.owner_actor_id=:o and (s.project_id is null or p.owner_actor_id=:o)"""
        if self.browser_view:
            sql += " and not " + _test_session("s")
            sql += " and (s.project_id is null or p.purpose <> 'knowlab-test')"
        if project_id is not None:
            sql += " and s.project_id=:p"
        if without_project:
            sql += " and s.project_id is null and s.kind='chat'"
        if not include_archived:
            sql += " and s.archived_at is null and p.archived_at is null"
        stmt, params = _activity_query(
            sql, {"o": owner_actor_id, "p": project_id}, page
        )
        rows = await self.session.execute(stmt, params)
        return [_session_view(_activity_row(row)) for row in rows.mappings()]

    async def archive_session(self, session_id: str, *, archived: bool) -> None:
        """从工作台移除（或找回）一段对话：只改标记，历史与审批日志都留着。"""
        await self.session.execute(
            text(
                "update workbench_sessions set archived_at = "
                + ("now()" if archived else "null")
                + " where id = :id"
            ),
            {"id": session_id},
        )

    async def set_session_thread(self, session_id: str, thread_id: str) -> None:
        if (
            not isinstance(thread_id, str)
            or not thread_id.strip()
            or len(thread_id) > 128
        ):
            raise StaleStateVersion("Invalid native thread")
        # Serialize the check across runners. A new statement after the lock
        # sees a concurrent winner, without deleting ambiguous legacy bindings.
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": f"workbench.thread:{thread_id}"},
        )
        bound = await self.session.scalar(
            text(f"""
                UPDATE workbench_sessions s SET thread_id=:t
                WHERE s.id=:id AND s.agent_target=ANY(:targets)
                  AND {_SESSION_ROUTE}
                  AND NOT EXISTS (
                      SELECT 1 FROM workbench_sessions other
                      WHERE other.thread_id=:t AND other.id<>s.id
                  )
                RETURNING s.id
            """),
            {
                "t": thread_id,
                "id": session_id,
                "targets": list(collaboration_runtime.runtime.targets),
            },
        )
        if bound is None:
            raise StaleStateVersion("Native thread recipient changed or ambiguous")

    async def touch_session(self, session_id: str) -> None:
        await self.session.execute(
            text("update workbench_sessions set last_active_at = now() where id = :id"),
            {"id": session_id},
        )

    async def cas_session_wheel(
        self,
        session_id: str,
        *,
        expected_version: int,
        wheel: str,
        active_task_id: str | None,
    ) -> int:
        r = await self.session.execute(
            text("""update workbench_sessions set wheel = :w, active_task_id = :t, state_version = state_version + 1, last_active_at = now()
                    where id = :id and state_version = :v returning state_version"""),
            {"w": wheel, "t": active_task_id, "id": session_id, "v": expected_version},
        )
        v = r.scalar_one_or_none()
        if v is None:
            raise StaleStateVersion(
                "session changed concurrently", session_id=session_id
            )
        return int(v)

    # ---------- events ----------
    async def append_event(
        self,
        *,
        session_id: str,
        kind: str,
        event_type: str,
        payload: dict,
        task_id: str | None = None,
        attempt_id: str | None = None,
        meter_connection_id: str | None = None,
    ) -> dict[str, Any]:
        await self.session.execute(
            text("select pg_advisory_xact_lock(hashtextextended(:s, 1))"),
            {"s": session_id},
        )
        r = await self.session.execute(
            text(
                "select coalesce(max(cursor), 0) + 1 from workbench_session_events where session_id = :s"
            ),
            {"s": session_id},
        )
        cursor = int(r.scalar_one())
        eid = str(uuid.uuid4())
        await self.session.execute(
            text("""insert into workbench_session_events (id, session_id, cursor, kind, event_type, payload, task_id, attempt_id)
                    values (:id, :s, :c, :k, :t, cast(:p as jsonb), :task, :attempt)"""),
            {
                "id": eid,
                "s": session_id,
                "c": cursor,
                "k": kind,
                "t": event_type,
                "p": _j(payload),
                "task": task_id,
                "attempt": attempt_id,
            },
        )
        if event_type == "thread/tokenUsage/updated" and "cost" in payload:
            await capture(self.session, eid, meter_connection_id)
        event = {
            "id": eid,
            "session_id": session_id,
            "cursor": cursor,
            "kind": kind,
            "type": event_type,
            "payload": payload,
            "task_id": task_id,
            "attempt_id": attempt_id,
        }
        await SqlOutboxRepository().enqueue(
            self.session,
            OutboxEvent(
                topic="workbench.session_event",
                aggregate_key=session_id,
                deduplication_key=f"evt:{eid}",
                payload=event,
            ),
        )
        return event

    async def append_event_once(
        self,
        *,
        session_id: str,
        kind: str,
        event_type: str,
        payload: dict,
        same: dict[str, Any],
        task_id: str | None = None,
        attempt_id: str | None = None,
    ) -> dict[str, Any] | None:
        """这段对话里还没有同样的事件才记。「同样」= 种类相同，而且内容里含有 same 的各项。

        先拿这段对话的锁再查：两处同时来记，后到的看得见先到的。已经有了就返回 None。
        """
        await self.session.execute(
            text("select pg_advisory_xact_lock(hashtextextended(:s, 1))"),
            {"s": session_id},
        )
        r = await self.session.execute(
            text("""select 1 from workbench_session_events
                    where session_id = :s and event_type = :t
                      and payload @> cast(:same as jsonb) limit 1"""),
            {"s": session_id, "t": event_type, "same": _j(same)},
        )
        if r.first() is not None:
            return None
        return await self.append_event(
            session_id=session_id,
            kind=kind,
            event_type=event_type,
            payload=payload,
            task_id=task_id,
            attempt_id=attempt_id,
        )

    async def browser_event_scope(self, session_id: str, *, owner_actor_id: str) -> str:
        # Include exclusions, not the event cursor. New messages and normal
        # approvals should not force a replay. No private identifier leaves here.
        row = (
            await self.session.execute(
                text(f"""select s.id, s.owner_actor_id, s.project_id,
                   array(select wt.id from workbench_tasks wt
                         where wt.session_id=s.id and {_test_task("wt")} order by wt.id),
                   array(select e.id from workbench_session_events e
                         where e.session_id=s.id and e.event_type='expert/delegation'
                           and not {_visible_delegation("e")} order by e.id),
                   array(select wi.id from workbench_interactions wi
                         where wi.session_id=s.id and ({_owner_wait("wi", True)}) is not true
                         order by wi.id),
                   array(select wi.id from workbench_interactions wi
                         where wi.session_id=s.id and wi.audience='owner'
                           and wi.status='pending' and wi.expires_at <= now()
                         order by wi.id)
                from workbench_sessions s where s.id=:session and s.owner_actor_id=:owner
                  and not {_test_session("s")}
                  and (s.project_id is null or exists (
                      select 1 from workbench_projects p
                      where p.id=s.project_id and p.owner_actor_id=s.owner_actor_id))"""),
                {"owner": owner_actor_id, "session": session_id},
            )
        ).first()
        if row is None:
            raise NotFound("conversation unavailable")
        return hashlib.sha256(json.dumps(list(row), default=str).encode()).hexdigest()

    async def list_events(
        self,
        *,
        session_id: str,
        after_cursor: int = 0,
        limit: int = 500,
        latest_user_prompt: bool = False,
    ) -> list[dict[str, Any]]:
        prompt_filter = (
            "AND e.event_type = 'turn/requested' AND NOT (e.payload ? 'operation_need') AND coalesce(e.payload->>'by', 'user') = 'user'"
            if latest_user_prompt
            else ""
        )
        order = "desc" if latest_user_prompt else "asc"
        # History remains readable after a decision or expiry. A previous
        # opening must not reissue a reply token, even before expiry is recorded.
        payload = "e.payload"
        if self.browser_view:
            payload = """case when e.event_type='interaction/opened' and not exists (
                        select 1 from workbench_interactions wi
                        where wi.session_id=e.session_id and wi.id::text=e.payload->>'interaction_id'
                          and wi.status='pending' and (wi.expires_at is null or wi.expires_at>now())
                    ) then e.payload - 'token' else e.payload end"""
        r = await self.session.execute(
            text(f"""select id, session_id, cursor, kind, event_type as type,
                    {payload} as payload, task_id, attempt_id, created_at
                    from workbench_session_events e where session_id = :s and cursor > :c {prompt_filter}
                    {("and " + _visible_browser_event()) if self.browser_view else ""} order by cursor {order} limit :l"""),
            {
                "s": session_id,
                "c": after_cursor,
                "l": 1 if latest_user_prompt else limit,
            },
        )
        events = [_event(m) for m in r.mappings().all()]
        if self.browser_view and events and not latest_user_prompt:
            # Physical cursor gaps can be private events. Match the page and SSE
            # filters, including the visible predecessor across a page boundary.
            previous = 0
            if after_cursor:
                previous = (
                    await self.session.scalar(
                        text(f"""
                    select e.cursor from workbench_session_events e
                    where e.session_id=:s and e.cursor<=:c and {_visible_browser_event()}
                    order by e.cursor desc limit 1
                """),
                        {"s": session_id, "c": after_cursor},
                    )
                    or 0
                )
            for event in events:
                event["previous_visible_cursor"] = previous
                previous = event["cursor"]
        return events

    async def latest_activity_events(
        self, *, session_id: str, after_cursor: int
    ) -> list[dict[str, Any]]:
        """Last activity signal and last timestamp since the current attempt started."""
        visible = "and " + _visible_browser_event() if self.browser_view else ""
        result = await self.session.execute(
            text(f"""with recent as not materialized (
                select id, cursor, kind, event_type as type, payload, created_at
                from workbench_session_events e
                where session_id = :s and cursor > :c {visible}
            ), selected as (
                (select * from recent order by cursor desc limit 1)
                union all
                (select * from recent where type in ('turn/started','turn/completed','item/completed')
                   or (type = 'item/started' and payload->'item'->>'type' in
                       ('mcpToolCall','commandExecution','agentMessage','reasoning'))
                 order by cursor desc limit 1)
            ) select distinct on (cursor) * from selected order by cursor"""),
            {"s": session_id, "c": after_cursor},
        )
        return [dict(row) for row in result.mappings()]

    async def conversation_digests(
        self, *, project_id: str, owner_actor_id: str
    ) -> list[dict[str, Any]]:
        """一个项目里的各段对话：几轮、第一句话。给专家挑着读。"""
        r = await self.session.execute(
            text(f"""select s.id, s.kind, s.title, s.created_at, s.last_active_at,
                           (select count(*) from workbench_session_events e
                             where e.session_id = s.id
                               and {_visible_browser_event()} and e.event_type = 'turn/completed') as turns,
                           (select e.payload->>'text' from workbench_session_events e
                             where e.session_id = s.id
                               and {_visible_browser_event()} and e.event_type = 'turn/requested'
                               and coalesce(e.payload->>'by', 'user') = 'user' and not (e.payload ? 'operation_need')
                             order by e.cursor limit 1) as first_message
                    from workbench_sessions s
                    where s.project_id = :p and s.owner_actor_id = :o and not {_retired_session("s")}
                    order by s.created_at, s.id"""),
            {"p": project_id, "o": owner_actor_id},
        )
        return [dict(m) for m in r.mappings().all()]

    async def permission_report_payloads(
        self, *, session_id: str, report_id: str
    ) -> list[dict[str, Any]]:
        result = await self.session.scalars(
            text("""
            SELECT payload FROM workbench_session_events
            WHERE session_id=:session AND event_type='agent/localPermission'
                AND payload->>'id'=:report
        """),
            {"session": session_id, "report": report_id},
        )
        return list(result)

    async def execution_source(
        self, session_id: str, event_id: str, owner: str
    ) -> dict | None:
        # Resolve an original browser-visible receipt. Do not return messages,
        # prompts, connection details or arguments in this projection.
        result = await self.session.execute(
            text(f"""
                SELECT e.event_type AS type, e.attempt_id, e.task_id, e.payload->'agent_dispatch' AS assignment,
                    e.payload->>'human_role' AS human_role, e.payload->>'ai_role' AS ai_role,
                    e.payload->>'role' AS role, e.payload->>'step_id' AS step_id,
                    e.payload->>'request_id' AS request_id,
                    e.payload->>'command_id' AS command_id, e.payload#>>'{{turn,id}}' AS turn_id,
                    e.payload#>>'{{turn,model}}' AS model, e.payload#>>'{{turn,modelProvider}}' AS provider,
                    e.payload->>'thread_id' AS thread_id, s.agent_target,
                    e.payload->'execution_tools' AS enabled_tools,
                    CASE WHEN e.event_type='attempt/opened' THEN (
                       SELECT CASE WHEN prior.event_type<>'agent/paused' THEN prior.payload->'agent_dispatch' END
                       FROM workbench_session_events prior
                       WHERE prior.session_id=e.session_id AND prior.task_id=e.task_id AND prior.cursor<e.cursor
                         AND prior.event_type IN ('task/received','agent/assigned','agent/paused')
                         AND prior.kind='task'
                         AND 1 = (SELECT count(*) FROM workbench_session_events start
                           WHERE start.session_id=e.session_id AND start.task_id=e.task_id
                             AND start.kind='task' AND start.event_type='task/received'
                             AND start.cursor<=prior.cursor AND start.payload->>'human_role'='per_step'
                             AND start.payload->>'ai_role'='per_step')
                       ORDER BY prior.cursor DESC LIMIT 1
                    ) END AS task_dispatch,
                    (SELECT original.payload->'agent_dispatch' FROM workbench_turn_requests req
                     JOIN workbench_session_events original ON original.session_id=req.session_id
                         AND original.cursor=req.cursor AND original.event_type='turn/requested'
                     WHERE req.session_id=e.session_id AND req.owner_actor_id=:owner
                       AND req.request_id=e.payload->>'request_id' AND req.command_id::text=e.payload->>'command_id'
                       AND original.payload->>'command_id'=req.command_id::text
                       AND original.payload->>'request_id'=req.request_id) AS original,
                    (SELECT count(*) FROM workbench_session_events other
                     WHERE other.session_id=e.session_id AND other.event_type=e.event_type AND
                      CASE WHEN e.event_type='attempt/opened' THEN other.attempt_id=e.attempt_id
                           ELSE other.payload->>'request_id'=e.payload->>'request_id' END) AS matches
                FROM workbench_session_events e JOIN workbench_sessions s ON s.id=e.session_id
                WHERE e.id=:event AND e.session_id=:session AND s.owner_actor_id=:owner
                    AND {_visible_browser_event()} AND (
                       (e.event_type='turn/accepted' AND e.kind='turn' AND e.task_id IS NULL
                        AND e.attempt_id IS NULL AND e.payload->>'by'='user')
                       OR (e.event_type='attempt/opened' AND e.kind='task'
                           AND e.payload->>'attempt_id'=e.attempt_id::text AND e.task_id IS NOT NULL))
            """),
            {"session": session_id, "event": event_id, "owner": owner},
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def usage_origins(
        self,
        owner: str,
        *,
        reference: str | None = None,
        session_id: str | None = None,
        event: str | None = None,
    ) -> list[dict]:
        """Read one original receipt, or the visible meters of one session or event."""
        if (reference is None) == (session_id is None) or (event and not session_id):
            raise ValueError("Specify one receipt or session")
        # The immutable outbox must still match the event, task and attempt.
        # Duplicate turn acknowledgements never pick a winner.
        where = "o.ref=:ref" if reference else "s.id=:session"
        if event:
            where += " AND origin.id=:event"
        rows = await self.session.execute(
            text(f"""
            SELECT o.ref,o.occurred,o.fact,o.ack,s.archived_at IS NOT NULL AS archived,
                origin.id AS opening
            FROM workbench_usage_outbox o
            JOIN workbench_meter_facts m ON m.ref=o.ref AND m.owner=o.owner
                AND m.fact=o.fact-'connection'
            JOIN workbench_sessions s ON s.id::text=o.fact->>'session'
                AND s.owner_actor_id=o.owner
            LEFT JOIN workbench_session_events u ON u.id=o.ref AND u.session_id=s.id
                AND u.event_type='thread/tokenUsage/updated'
            LEFT JOIN LATERAL (SELECT (array_agg(e.id))[1] AS id FROM workbench_session_events e WHERE e.session_id=s.id
                AND {_visible_session_entry("e")} AND (
                    (o.fact->>'attempt' IS NOT NULL AND e.event_type='attempt/opened'
                        AND e.attempt_id::text=o.fact->>'attempt'
                        AND e.task_id::text=o.fact->>'task')
                    OR (o.fact->>'attempt' IS NULL AND o.fact->>'task' IS NULL
                        AND e.event_type='turn/accepted' AND e.kind='turn'
                        AND e.payload->>'by'='user'
                        AND e.payload->>'thread_id'=nullif(u.payload->>'threadId','')
                        AND e.payload#>>'{{turn,id}}'=nullif(u.payload->>'turnId','')
                        AND EXISTS (
                            SELECT 1 FROM workbench_turn_requests r
                            WHERE r.session_id=e.session_id AND r.owner_actor_id=o.owner
                            AND r.request_id=e.payload->>'request_id'
                            AND r.command_id::text=e.payload->>'command_id'
                            AND r.cursor<u.cursor
                        ))
                )
                HAVING count(*)=1) origin ON true
            WHERE {where} AND o.owner=:owner
                AND o.fact->>'source'='knowbench' AND NOT {_test_session("s")}
                AND (o.fact->>'kind'<>'conversation'
                    OR (u.id IS NOT NULL AND {_visible_session_entry("u")}))
            ORDER BY o.occurred,o.ref
            """),
            dict(owner=owner, ref=reference, event=event, session=session_id),
        )
        return [dict(r) for r in rows.mappings()]

    async def usage_history(
        self, session_id: str, thread_id: str, turn_id: str | None
    ) -> list[dict[str, Any]]:
        """Locked by the writer. Return the last thread total and this turn's receipts."""
        rows = await self.session.execute(
            text("""
                WITH reports AS NOT MATERIALIZED (
                    SELECT cursor, payload->>'turnId' AS turn_id,
                           coalesce(payload->'tokenUsage',payload->'usage') AS report,
                           payload#>'{cost,call_tokens}' AS call_tokens,
                           payload#>'{cost,price}' AS price
                    FROM workbench_session_events
                    WHERE session_id=:session AND event_type='thread/tokenUsage/updated'
                      AND coalesce(payload->>'threadId',payload#>>'{thread,id}',
                                   payload#>>'{turn,threadId}',payload#>>'{item,threadId}')=:thread
                )
                SELECT turn_id,report,call_tokens,price FROM reports
                WHERE turn_id IS NOT DISTINCT FROM CAST(:turn AS text)
                   OR cursor=(SELECT max(cursor) FROM reports
                              WHERE jsonb_typeof(report->'total')='object')
                ORDER BY cursor DESC
            """),
            {"session": session_id, "thread": thread_id, "turn": turn_id},
        )
        return [dict(row) for row in rows.mappings()]

    async def native_change_events(
        self, session_id: str, thread: str, turn: str, item: str
    ) -> list[dict[str, Any]]:
        result = await self.session.execute(
            text("""
                SELECT e.event_type AS type, e.payload
                FROM workbench_session_events e
                WHERE e.session_id=:sid AND e.kind='item'
                  AND e.payload->>'threadId'=:thread AND e.payload->>'turnId'=:turn
                  AND ((e.event_type IN ('item/started','item/completed')
                       AND e.payload#>>'{item,id}'=:item)
                    OR (e.event_type='item/fileChange/patchUpdated' AND e.payload->>'itemId'=:item))
                ORDER BY e.cursor LIMIT 65
            """),
            {"sid": session_id, "thread": thread, "turn": turn, "item": item},
        )
        return [dict(row) for row in result.mappings()]

    async def file_version_events(
        self, session_id: str, event_id: str
    ) -> list[dict[str, Any]]:
        # Read a single snapshot. A thread can contain many turns and the same
        # native turn id may also occur in a different thread.
        rows = await self.session.execute(
            text(f"""
                WITH original AS (
                    SELECT e.id, e.session_id, e.payload->>'threadId' AS thread,
                           e.payload->>'turnId' AS turn
                    FROM workbench_session_events e
                    WHERE e.session_id=:sid AND e.id=:source AND e.kind='item'
                      AND e.event_type='item/completed' AND e.payload#>>'{{item,type}}'='fileChange'
                      AND {_visible_browser_event()}
                )
                SELECT e.id::text AS id,e.cursor,e.event_type AS type,e.payload,e.task_id,e.attempt_id
                FROM original o JOIN workbench_session_events e ON e.session_id=o.session_id
                WHERE (e.id=o.id OR (
                    e.payload->>'threadId'=o.thread
                    AND coalesce(e.payload->>'turnId', e.payload#>>'{{turn,id}}')=o.turn
                    AND (e.event_type IN ('turn/diff/updated','turn/completed')
                      OR (e.event_type='item/completed' AND e.payload#>>'{{item,type}}'='fileChange'))
                )) AND {_visible_browser_event()}
                ORDER BY (e.id=o.id) DESC,e.cursor LIMIT 129
            """),
            {"sid": session_id, "source": event_id},
        )
        return [dict(row) for row in rows.mappings()]

    async def task_file_origins(
        self, task_id: str, *, owner_actor_id: str
    ) -> list[dict[str, str]]:
        # The native host sends item notifications before or after bind_turn.
        # Resolve from durable records on read, never from the current wheel.
        # A reported file change does not prove a write on the paired device.
        rows = await self.session.execute(
            text(f"""
                WITH target AS (
                    SELECT t.id, t.session_id FROM workbench_tasks t
                    JOIN workbench_sessions s ON s.id=t.session_id
                    WHERE t.id=:task AND t.owner_actor_id=:owner AND s.owner_actor_id=:owner
                      AND NOT {_test_task("t")} AND NOT {_test_session("s")}
                      AND s.archived_at IS NULL
                      AND (s.project_id IS NULL OR EXISTS (
                          SELECT FROM workbench_projects p WHERE p.id=s.project_id
                            AND p.owner_actor_id=:owner))
                ), changes AS (
                    SELECT e.id, e.session_id, e.cursor, e.task_id, e.attempt_id,
                        e.payload->>'threadId' AS thread, e.payload->>'turnId' AS turn,
                        e.payload#>>'{{item,status}}' AS status,
                        count(*) OVER (PARTITION BY e.session_id,e.payload->>'threadId',
                            e.payload->>'turnId',e.payload#>>'{{item,id}}') AS copies
                    FROM workbench_session_events e JOIN target t ON t.session_id=e.session_id
                    WHERE e.event_type='item/completed' AND e.kind='item'
                      AND e.payload#>>'{{item,type}}'='fileChange'
                      AND jsonb_typeof(e.payload#>'{{item,id}}')='string'
                      AND e.payload#>>'{{item,id}}'<>''
                      AND jsonb_typeof(e.payload->'turnId')='string'
                      AND jsonb_typeof(e.payload->'threadId')='string'
                      AND {_visible_browser_event()}
                )
                SELECT c.id AS change_id, opened.id AS opening_id, a.id AS attempt_id
                FROM target t JOIN changes c ON c.session_id=t.session_id
                JOIN workbench_attempts a ON a.task_id=t.id AND a.session_id=t.session_id
                  AND a.thread_id=c.thread AND a.thread_id<>''
                  AND (a.refs->>'runtime_turn_id'=c.turn OR a.turn_ids ? c.turn)
                JOIN workbench_session_events opened ON opened.session_id=t.session_id
                  AND opened.task_id=t.id AND opened.attempt_id=a.id
                  AND opened.kind='task' AND opened.event_type='attempt/opened'
                  AND opened.payload->>'attempt_id'=a.id::text
                  AND opened.payload->'agent_dispatch'=a.refs->'agent_dispatch'
                  AND opened.cursor<c.cursor
                WHERE c.turn<>'' AND c.copies=1 AND c.status='completed'
                  AND (c.task_id IS NULL OR c.task_id=t.id)
                  AND (c.attempt_id IS NULL OR c.attempt_id=a.id)
                  AND jsonb_typeof(a.refs->'agent_dispatch')='object'
                  AND NOT (a.refs ? 'instruction_quote')
                  AND (a.refs->>'runtime_turn_id' IS NULL OR a.refs->>'runtime_turn_id'=c.turn)
                  AND (a.turn_ids='[]'::jsonb OR a.turn_ids=jsonb_build_array(c.turn))
                  AND NOT EXISTS (SELECT FROM workbench_session_events x
                    WHERE x.session_id=t.session_id AND (
                       (x.event_type='attempt/opened' AND x.attempt_id=a.id AND x.id<>opened.id)
                       OR (x.event_type='turn/accepted' AND x.payload#>>'{{turn,id}}'=c.turn
                           AND {_possibly_same_thread("x", "c.thread")})))
                  AND NOT EXISTS (SELECT FROM workbench_attempts b
                    WHERE b.session_id=t.session_id AND b.id<>a.id AND (b.thread_id IS NULL OR b.thread_id=c.thread)
                      AND (b.refs->>'runtime_turn_id'=c.turn OR b.turn_ids ? c.turn))
                ORDER BY c.cursor
            """),
            {"task": task_id, "owner": owner_actor_id},
        )
        return [{k: str(v) for k, v in row.items()} for row in rows.mappings()]

    async def execution_observations(
        self,
        session_id: str,
        turn_id: str,
        thread_id: str | None,
        *,
        after_cursor: int = 0,
    ) -> list[dict]:
        if not thread_id:
            return []
        # One unambiguous work item must own the turn. An old attempt can
        # carry the settled id even when no separate runtime binding exists.
        result = await self.session.execute(
            text(f"""
                WITH sources AS (
                    SELECT id FROM workbench_session_events ack
                    WHERE session_id=:session AND event_type='turn/accepted'
                      AND payload#>>'{{turn,id}}'=:turn AND {_possibly_same_thread("ack", ":thread")}
                    UNION ALL
                    SELECT id FROM workbench_attempts WHERE session_id=:session AND (thread_id IS NULL OR thread_id=:thread)
                      AND (refs->>'runtime_turn_id'=:turn OR turn_ids ? :turn)
                )
                SELECT e.id::text AS event_id, e.event_type AS type, e.payload->>'threadId' AS thread_id,
                    e.payload#>>'{{turn,model}}' AS model,
                    e.payload#>>'{{turn,modelProvider}}' AS provider,
                    e.payload->>'reported_family' AS family,
                    CASE WHEN e.payload#>>'{{item,type}}'='mcpToolCall' THEN 'tool'
                         ELSE e.payload->>'registry_action' END AS action,
                    e.payload#>>'{{item,id}}' AS item_id,
                    e.payload->'cost'->'call_tokens' AS tokens
                FROM workbench_session_events e
                WHERE (SELECT count(*) FROM sources)=1 AND e.session_id=:session
                  AND e.cursor>:after_cursor
                  AND {_same_turn("e", ":thread", ":turn")}
                  AND {_visible_browser_event()} AND (
                   (e.event_type IN ('turn/started','turn/completed') AND e.payload#>>'{{turn,id}}'=:turn)
                   OR (e.event_type IN ('thread/tokenUsage/updated','item/completed')
                       AND e.payload->>'turnId'=:turn))
                ORDER BY e.cursor LIMIT 1001
            """),
            {
                "session": session_id,
                "thread": thread_id,
                "turn": turn_id,
                "after_cursor": after_cursor,
            },
        )
        return [dict(row) for row in result.mappings()]

    async def list_record_events(
        self, *, session_id: str, types: tuple[str, ...], visible_only: bool = False
    ) -> list[dict[str, Any]]:
        """一段对话里指定种类的全部事件，按先后。不分页：分页在记录上做，不在事件上做。"""
        r = await self.session.execute(
            text(f"""select id, session_id, cursor, kind, event_type as type, payload, task_id, attempt_id, created_at
                    from workbench_session_events e
                    where session_id = :s and event_type = any(:types)
                    {("and " + _visible_browser_event()) if self.browser_view or visible_only else ""} order by cursor asc"""),
            {"s": session_id, "types": list(types)},
        )
        return [_event(m) for m in r.mappings().all()]

    async def latest_call_event(
        self, call: dict, event_type: str, *, before: int | None = None
    ) -> dict[str, Any] | None:
        sql = """select payload from workbench_session_events
                 where task_id = :task and attempt_id = :attempt and event_type = :type
                   and payload->>'call_id' = :call"""
        params = {
            "task": call["task_id"],
            "attempt": call["attempt_id"],
            "type": event_type,
            "call": str(call["id"]),
        }
        if before is not None:
            sql += " and cursor < :before"
            params["before"] = before
        return await self.session.scalar(
            text(sql + " order by cursor desc limit 1"), params
        )

    async def latest_task_payload(
        self, task_id: str, event_type: str
    ) -> dict[str, Any] | None:
        return await self.session.scalar(
            text("""SELECT payload FROM workbench_session_events
                    WHERE task_id=:task AND event_type=:type ORDER BY cursor DESC LIMIT 1"""),
            {"task": task_id, "type": event_type},
        )

    async def list_task_events(
        self, task_id: str, *, types: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        """一个委托名下、指定种类的事件，按先后。步骤视图用：每一次验收的结果记在这里。"""
        r = await self.session.execute(
            text("""select id, session_id, cursor, kind, event_type as type, payload, task_id, attempt_id, created_at
                    from workbench_session_events
                    where task_id = :t and event_type = any(:types) order by cursor asc"""),
            {"t": task_id, "types": list(types)},
        )
        return [_event(m) for m in r.mappings().all()]

    async def list_turn_items(
        self, *, session_id: str, turn_ids: list[str]
    ) -> list[dict[str, Any]]:
        """这几轮里做完的动作（查询、命令）。Codex 发来的事件不带委托编号，按轮次找。"""
        if not turn_ids:
            return []
        r = await self.session.execute(
            text("""select id, session_id, cursor, kind, event_type as type, payload, task_id, attempt_id, created_at
                    from workbench_session_events
                    where session_id = :s and event_type = 'item/completed'
                      and payload->>'turnId' = any(:turns)
                      and payload->'item'->>'type' in ('mcpToolCall', 'commandExecution')
                    order by cursor asc"""),
            {"s": session_id, "turns": list(turn_ids)},
        )
        return [_event(m) for m in r.mappings().all()]

    # ---------- tasks ----------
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

    async def get_task(
        self,
        task_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
    ) -> dict[str, Any]:
        sql = (
            f"select {_task_projection(self.browser_view and not for_update)} from workbench_tasks t where t.id = :id"
            + (" for update" if for_update else "")
        )
        r = await self.session.execute(text(sql), {"id": task_id})
        row = r.mappings().first()
        if row is None or (
            owner_actor_id is not None and str(row["owner_actor_id"]) != owner_actor_id
        ):
            raise NotFound("task not found", task_id=task_id)
        if self.browser_view:
            if row["pack_source"] == "service-answer":
                raise NotFound("task not found", task_id=task_id)
            retired, trial = (
                await self.session.execute(
                    text(
                        f"select {_retired_task('t')}, {_trial_task('t')} from workbench_tasks t where t.id=:id"
                    ),
                    {"id": task_id},
                )
            ).one()
            if retired:
                raise NotFound("task not found", task_id=task_id)
            if trial:
                raise TestManagedInKnowlab("Manage this test in knowlab")
        return _task_row(row)

    async def list_tasks(
        self,
        *,
        owner_actor_id: str,
        session_id: str | None = None,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = (
            f"select {_task_projection(self.browser_view)} from workbench_tasks t where owner_actor_id = :o"
            + (" and not " + _test_task("t") if self.browser_view else "")
            + (" and session_id = :s" if session_id else "")
            + (" and project_id = :p" if project_id else "")
            + " order by created_at desc"
        )
        r = await self.session.execute(
            text(sql), {"o": owner_actor_id, "s": session_id, "p": project_id}
        )
        return [_task_row(m) for m in r.mappings().all()]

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
              exists(select 1 from workbench_attempts a where a.task_id=t.id
                     and a.refs->'usage_pending' is not null) as cost_pending,
              (select coalesce(sum(b.amount),0) from workbench_budget_ledger b
                 where b.task_id=t.id and b.entry='consume') as consumed,
              array(select i.id::text from workbench_interactions i
                 where i.task_id=t.id and i.session_id=s.id
                   and i.status='pending' and (i.expires_at is null or i.expires_at>statement_timestamp())
                   and {_owner_wait("i", True)} and {_ACTIONABLE}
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
                and {_visible_browser_event()}
            ) evidence
            where t.owner_actor_id=:owner and not {_test_task("t")} and not {_test_session("s")}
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

    async def list_nonterminal_tasks(self) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                "select * from workbench_tasks where state not in ('SUCCEEDED','REJECTED','FAILED','CANCELLED') order by created_at"
            )
        )
        return [dict(m) for m in r.mappings().all()]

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

    # ---------- interactions ----------
    async def insert_interaction(
        self,
        *,
        session_id: str,
        task_id: str | None,
        attempt_id: str | None,
        kind: str,
        prompt: dict,
        subject_digest: str | None,
        token: str,
        target_state_version: int | None,
        expires_at,
    ) -> str:
        iid = str(uuid.uuid4())
        await self.session.execute(
            text("""insert into workbench_interactions (id, session_id, task_id, attempt_id, kind, prompt, subject_digest, token_hash, target_state_version, expires_at)
                    values (:id, :s, :t, :a, :k, cast(:p as jsonb), :d, :h, :v, :e)"""),
            {
                "id": iid,
                "s": session_id,
                "t": task_id,
                "a": attempt_id,
                "k": kind,
                "p": _j(prompt),
                "d": subject_digest,
                "h": token_hash(token),
                "v": target_state_version,
                "e": expires_at,
            },
        )
        return iid

    async def get_interaction(
        self,
        interaction_id: str,
        *,
        for_update: bool = False,
        owner_actor_id: str | None = None,
    ) -> dict[str, Any]:
        owner_filter = ""
        params = {"id": interaction_id}
        if owner_actor_id is not None:
            owner_filter = " AND EXISTS (SELECT 1 FROM workbench_sessions s WHERE s.id = workbench_interactions.session_id AND s.owner_actor_id = :owner)"
            params["owner"] = owner_actor_id
        r = await self.session.execute(
            text(
                "select * from workbench_interactions where id = :id"
                + owner_filter
                + (
                    " and " + _owner_wait("workbench_interactions", self.browser_view)
                    if self.browser_view or owner_actor_id is not None
                    else ""
                )
                + (" for update" if for_update else "")
            ),
            params,
        )
        row = r.mappings().first()
        if row is None:
            raise NotFound("interaction not found", interaction_id=interaction_id)
        return dict(row)

    async def list_interactions(
        self, *, session_id: str, status: str | None = "pending"
    ) -> list[dict[str, Any]]:
        sql = (
            "select * from workbench_interactions i where session_id = :s"
            + (" and " + _owner_wait("i", True) if self.browser_view else "")
            + (" and status = :st" if status else "")
            + (
                " and (i.expires_at is null or i.expires_at > now())"
                if status == "pending"
                else ""
            )
            + " order by created_at"
        )
        r = await self.session.execute(text(sql), {"s": session_id, "st": status})
        return [dict(m) for m in r.mappings().all()]

    async def owner_interaction_page(
        self,
        *,
        owner_actor_id: str,
        status: str | None,
        limit: int,
        after: str | None,
        expert_only: bool,
    ) -> dict[str, Any]:
        """One snapshot for the cursor, badges and exact set of distinct waits."""
        conditions = ["s.owner_actor_id=:owner", _owner_wait("i", self.browser_view)]
        if self.browser_view and status == "pending":
            conditions.append(_ACTIONABLE)
        params: dict[str, Any] = {"owner": owner_actor_id, "after": after, "n": limit}
        if status:
            conditions.append("i.status=:status")
            params["status"] = status
        if status == "pending":
            conditions.append(
                "(i.expires_at is null or i.expires_at>statement_timestamp())"
            )
        if expert_only:
            conditions.append("i.task_id is not null")
        # Rank only keys, never aggregate prompts, answers or tokens into the totals.
        result = await self.session.execute(
            text(f"""
                with visible as (
                    select i.id, s.project_id, i.task_id,
                        row_number() over (
                            order by i.expires_at nulls last, i.created_at, i.id
                        ) as pos
                    from workbench_interactions i
                    join workbench_sessions s on s.id=i.session_id
                    where {" and ".join(conditions)}
                ), totals as (
                    select count(*) as total,
                        case when cast(:after as uuid) is null then 0
                             else max(pos) filter (where id=cast(:after as uuid)) end as anchor,
                        (select jsonb_object_agg(project_id, n) from (
                            select project_id, count(*) n from visible
                            where project_id is not null group by project_id
                        ) projects) as counts,
                        array_agg(distinct task_id) filter (where task_id is not null) as tasks
                    from visible
                )
                select i.id, i.session_id, i.task_id, i.attempt_id, i.kind, i.status,
                       i.prompt, i.target_state_version, i.expires_at, i.created_at,
                       total, anchor, case when pos is null or pos=anchor+1 then counts end as counts,
                       case when pos is null or pos=anchor+1 then tasks end as tasks
                from totals
                left join visible v on v.pos > anchor and v.pos <= anchor+:n
                left join workbench_interactions i on i.id=v.id
                order by pos
            """),
            params,
        )
        records = result.mappings().all()
        first = records[0]
        if first["anchor"] is None:
            raise StaleStateVersion("Reload pending actions")
        rows = [
            {
                k: v
                for k, v in record.items()
                if k not in {"total", "anchor", "counts", "tasks"}
            }
            for record in records
            if record["id"] is not None
        ]
        more = first["anchor"] + len(rows) < first["total"]
        return {
            "rows": rows,
            "total": first["total"],
            "project_counts": first["counts"] or {},
            "next": str(rows[-1]["id"]) if more else None,
            "task_ids": {str(t) for t in first["tasks"] or ()},
        }

    async def interaction_opened_cursor(
        self, *, session_id: str, interaction_id: str
    ) -> int | None:
        r = await self.session.execute(
            text("""select cursor from workbench_session_events
                    where session_id = :s and event_type = 'interaction/opened'
                      and payload->>'interaction_id' = :i order by cursor limit 1"""),
            {"s": session_id, "i": interaction_id},
        )
        found = r.scalar_one_or_none()
        return None if found is None else int(found)

    async def expire_session_wait(
        self, *, session_id: str, interaction_id: str, token: str
    ) -> bool:
        row = await self.session.scalar(
            text("""
            update workbench_interactions set status='expired', consumed_at=now()
            where id=:id and session_id=:session and task_id is null
                and status='pending' and token_hash=:digest returning id
        """),
            {"id": interaction_id, "session": session_id, "digest": token_hash(token)},
        )
        return row is not None

    async def task_waits(self, task_id: str) -> list[dict[str, Any]]:
        rows = await self.session.execute(
            text("""select id, session_id, task_id, attempt_id, audience, target_state_version,
                           kind, prompt->'subject'->>'request_id' as request_id,
                           prompt->'subject'->>'capability_call_id' as capability_call_id,
                           prompt->'subject'->>'threadId' as thread_id,
                           prompt->'subject'->>'turnId' as turn_id
                    from workbench_interactions where task_id=:task and status='pending'
                      and (kind<>'resource_permission' or target_state_version is not null)
                    order by created_at, id for update"""),
            {"task": task_id},
        )
        return [dict(row) for row in rows.mappings()]

    async def point_to_wait(
        self, task_id: str, *, version: int, interaction_id: str, waiting_reason: str
    ) -> None:
        # A display pointer isn't an authorization or a new revision. Every
        # remaining decision still addresses the same immutable turn.
        result = await self.session.execute(
            text("""update workbench_tasks t
                    set active_interaction_id=:iid, waiting_reason=:reason
                    where t.id=:task and state='WAITING' and state_version=:version
                      and exists (select 1 from workbench_interactions i
                          where i.id=:iid and i.task_id=t.id and i.session_id=t.session_id
                            and i.status='pending' and i.target_state_version=:version)
                    returning t.id"""),
            {
                "task": task_id,
                "version": version,
                "iid": interaction_id,
                "reason": waiting_reason,
            },
        )
        if result.scalar_one_or_none() is None:
            raise StaleStateVersion("the remaining request changed", task_id=task_id)

    async def consume_interaction(
        self, interaction_id: str, *, response: dict, responded_by: str
    ) -> bool:
        """原子消费：只有 pending 且未过期的那一行会被改；返回是否消费成功。"""
        r = await self.session.execute(
            text(f"""update workbench_interactions set status = 'consumed', response = cast(:r as jsonb), consumed_at = now(), responded_by = :by
                    where id = :id and status = 'pending' and (expires_at is null or expires_at > statement_timestamp())
                      and {_owner_wait("workbench_interactions", self.browser_view)}
                      and exists (select 1 from workbench_sessions s where s.id=workbench_interactions.session_id
                        and s.owner_actor_id=:by)
                    returning id"""),
            {"r": _j(response), "by": responded_by, "id": interaction_id},
        )
        return r.scalar_one_or_none() is not None

    async def cancel_pending_interactions(
        self, *, task_id: str, reason: str, attempt_id: str | None = None
    ) -> int:
        r = await self.session.execute(
            text("""update workbench_interactions set status = 'cancelled', response = cast(:r as jsonb), consumed_at = now()
                    where task_id = :t and status = 'pending'
                    and (cast(:attempt as uuid) is null or attempt_id=:attempt) returning id"""),
            {"r": _j({"cancelled": reason}), "t": task_id, "attempt": attempt_id},
        )
        return len(r.all())

    # ---------- artifacts ----------
    async def put_artifact(
        self,
        *,
        task_id: str,
        attempt_id: str | None,
        name: str,
        kind: str,
        content: Any,
        workspace_path: str | None = None,
        workspace_sha256: str | None = None,
    ) -> dict[str, Any]:
        body = _j(content)
        digest = hashlib.sha256(body.encode()).hexdigest()
        await self.session.execute(
            text("select pg_advisory_xact_lock(hashtextextended(:k, 2))"),
            {"k": f"{task_id}:{name}"},
        )
        r = await self.session.execute(
            text(
                "select coalesce(max(version), 0) + 1 from workbench_artifacts where task_id = :t and name = :n"
            ),
            {"t": task_id, "n": name},
        )
        version = int(r.scalar_one())
        aid = str(uuid.uuid4())
        await self.session.execute(
            text("""insert into workbench_artifacts (id, task_id, attempt_id, name, version, kind, content, digest, workspace_path, workspace_sha256)
                    values (:id, :t, :a, :n, :v, :k, cast(:c as jsonb), :d, :w, :sha)"""),
            {
                "id": aid,
                "t": task_id,
                "a": attempt_id,
                "n": name,
                "v": version,
                "k": kind,
                "c": body,
                "d": digest,
                "w": workspace_path,
                "sha": workspace_sha256,
            },
        )
        return {
            "id": aid,
            "task_id": task_id,
            "name": name,
            "version": version,
            "kind": kind,
            "digest": digest,
        }

    async def get_artifact(
        self, *, task_id: str, name: str, version: int | None = None
    ) -> dict[str, Any] | None:
        sql = "select * from workbench_artifacts where task_id = :t and name = :n" + (
            " and version = :v" if version else " order by version desc limit 1"
        )
        r = await self.session.execute(
            text(sql), {"t": task_id, "n": name, "v": version}
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def list_artifacts(self, task_id: str) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                "select id, task_id, attempt_id, name, version, kind, digest, workspace_path, created_at from workbench_artifacts where task_id = :t order by name, version"
            ),
            {"t": task_id},
        )
        return [dict(m) for m in r.mappings().all()]

    async def artifact_contents(self, task_id: str) -> dict[str, Any]:
        """一个委托的全部交回物的内容，按交回物的编号取。每个版本都在，不只最新的。"""
        r = await self.session.execute(
            text("select id, content from workbench_artifacts where task_id = :t"),
            {"t": task_id},
        )
        return {str(m["id"]): m["content"] for m in r.mappings().all()}

    async def list_artifacts_with_content(self, task_id: str) -> list[dict[str, Any]]:
        """底稿页用：每个名字取最新版本，带内容。"""
        r = await self.session.execute(
            text(
                """select distinct on (name) id, task_id, attempt_id, name, version, kind, content, digest, workspace_path, workspace_sha256, created_at
                   from workbench_artifacts where task_id = :t order by name, version desc"""
            ),
            {"t": task_id},
        )
        return [dict(m) for m in r.mappings().all()]

    # ---------- 作为运行方跑分身测试（SDD 0027 §3.4）----------
    async def actor_for_subject(self, subject: str) -> str | None:
        r = await self.session.execute(
            text(
                "select id from auth_user where subject = :s order by created_at limit 1"
            ),
            {"s": subject},
        )
        found = r.scalar_one_or_none()
        return None if found is None else str(found)

    async def interaction_token(
        self, *, session_id: str, interaction_id: str
    ) -> str | None:
        r = await self.session.execute(
            text("""select payload->>'token' from workbench_session_events
                    where session_id = :s and event_type = 'interaction/opened'
                      and payload->>'interaction_id' = :i order by cursor limit 1"""),
            {"s": session_id, "i": interaction_id},
        )
        return r.scalar_one_or_none()

    async def record_instruction_rate(
        self, owner: str, policy: str, tariff: dict[str, Any]
    ) -> None:
        await self.session.execute(
            text("""INSERT INTO workbench_instruction_rates (owner_actor_id, policy, tariff)
              VALUES (:owner, :policy, cast(:tariff as jsonb))
              ON CONFLICT (owner_actor_id, policy) DO NOTHING"""),
            {"owner": owner, "policy": policy, "tariff": _j(tariff)},
        )

    async def instruction_rates(
        self, owner: str, policies: list[str]
    ) -> list[dict[str, Any]]:
        result = await self.session.execute(
            text("""SELECT tariff FROM workbench_instruction_rates
                    WHERE owner_actor_id = :owner AND policy = ANY(:policies)"""),
            {"owner": owner, "policies": policies},
        )
        return list(result.scalars())

    async def insert_test_run(
        self, run: dict[str, Any], cases: list[dict[str, Any]]
    ) -> None:
        cols = list(run)
        inserted = await self.session.execute(
            text(
                f"insert into workbench_test_runs ({', '.join(cols)}) values ("
                + ", ".join(
                    f"cast(:{c} as jsonb)" if c == "request" else f":{c}" for c in cols
                )
                + ") on conflict (run_id) do nothing returning run_id"
            ),
            {c: (_j(run[c]) if c == "request" else run[c]) for c in cols},
        )
        if inserted.scalar_one_or_none() is None:
            prior = await self.get_test_run(run["run_id"])
            if prior is None or (prior["caller"], prior["digest"]) != (
                run["caller"],
                run["digest"],
            ):
                raise KnowbotTestConflict(
                    "this run id was submitted with other content", run_id=run["run_id"]
                )
            return
        for case in cases:
            await self.session.execute(
                text(
                    """insert into workbench_test_cases (run_id, case_id, position)
                       values (:r, :c, :p)"""
                ),
                {"r": run["run_id"], "c": case["case_id"], "p": case["position"]},
            )

    async def get_test_run(
        self, run_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                "select * from workbench_test_runs where run_id = :r"
                + (" for update" if for_update else "")
            ),
            {"r": run_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def list_test_runs(
        self, *, statuses: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                """select * from workbench_test_runs where status = any(:s)
                   order by created_at"""
            ),
            {"s": list(statuses)},
        )
        return [dict(m) for m in r.mappings().all()]

    async def update_test_run(self, run_id: str, **changes: Any) -> None:
        allowed = {
            "status",
            "spent",
            "waited_seconds",
            "error",
            "started_at",
            "finished_at",
            "cleanup_after",
            "blocked_reason",
            "blocked_logged_at",
        }
        assert set(changes) <= allowed, sorted(set(changes) - allowed)
        sets = ", ".join(f"{k} = :{k}" for k in changes)
        await self.session.execute(
            text(f"update workbench_test_runs set {sets} where run_id = :run_id"),
            {**changes, "run_id": run_id},
        )

    async def test_run_spent(self, run_id: str) -> Decimal:
        """Read the known cost without rewriting historical test results."""
        result = await self.session.execute(
            text(
                """select greatest(r.spent, (
                     select coalesce(sum((t.budget->>'used')::numeric), 0)
                     from workbench_test_cases c
                     join workbench_tasks t on t.id = c.task_id
                     where c.run_id = r.run_id and c.result is not null
                   )) from workbench_test_runs r where r.run_id = :r"""
            ),
            {"r": run_id},
        )
        return Decimal(result.scalar_one())

    async def reconcile_test_run_spent(self, run_id: str) -> None:
        # Serialize competing snapshots before summing. Only recorded cases are
        # included: progress adds the active case separately. Costs are monotonic;
        # keep the durable total after task retention deletes the source rows.
        await self.get_test_run(run_id, for_update=True)
        await self.update_test_run(run_id, spent=await self.test_run_spent(run_id))

    async def update_test_run_if_active(self, run_id: str, **changes: Any) -> bool:
        """只在测试还在跑（accepted、running、waiting）时改：knowlab 已经取消的不改回别的
        状态（推进器与取消同时到时不互相盖）。回改没改成。"""
        allowed = {
            "status",
            "spent",
            "error",
            "started_at",
            "finished_at",
            "cleanup_after",
            "blocked_reason",
        }
        assert set(changes) <= allowed, sorted(set(changes) - allowed)
        sets = ", ".join(f"{k} = :{k}" for k in changes)
        r = await self.session.execute(
            text(
                f"""update workbench_test_runs set {sets} where run_id = :run_id
                    and status in ('accepted', 'running', 'waiting')
                    returning run_id"""
            ),
            {**changes, "run_id": run_id},
        )
        return r.first() is not None

    async def test_run_for_task(self, task_id: str) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                """select r.* from workbench_test_runs r
                   join workbench_test_cases c on c.run_id = r.run_id
                   where c.task_id = :t"""
            ),
            {"t": task_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def test_case_ref(self, task_id: str) -> str | None:
        """测试用例委托在 knowbase 那边的授权 ref：knowlab 签这条用例的测试授权用的
        `<run_id>:<case_id>`（knowlab knowbot_test_data.with_test_set 这么拼；契约里用例
        不带 ref，run_id、case_id 在交来的请求里本就有）。"""
        r = await self.session.execute(
            text(
                """select run_id, case_id from workbench_test_cases
                   where task_id = :t limit 1"""
            ),
            {"t": task_id},
        )
        row = r.first()
        return f"{row[0]}:{row[1]}"[:255] if row else None

    async def is_test_session(self, session_id: str) -> bool:
        r = await self.session.execute(
            text("select 1 from workbench_test_cases where session_id = :s limit 1"),
            {"s": session_id},
        )
        return r.first() is not None

    # ---------- 作为运行方跑孵化的一轮（专家孵化方案第八节）----------
    async def insert_incubation(self, row: dict[str, Any]) -> None:
        cols = list(row)
        await self.session.execute(
            text(
                f"insert into workbench_incubations ({', '.join(cols)}) values ("
                + ", ".join(
                    f"cast(:{c} as jsonb)" if c in INCUBATION_JSON else f":{c}"
                    for c in cols
                )
                + ") on conflict (incubation_id) do nothing"
            ),
            {c: (_j(row[c]) if c in INCUBATION_JSON else row[c]) for c in cols},
        )

    async def get_incubation(
        self, incubation_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                "select * from workbench_incubations where incubation_id = :i"
                + (" for update" if for_update else "")
            ),
            {"i": incubation_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def list_incubations(
        self, *, statuses: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                """select * from workbench_incubations where status = any(:s)
                   order by created_at"""
            ),
            {"s": list(statuses)},
        )
        return [dict(m) for m in r.mappings().all()]

    async def update_incubation(self, incubation_id: str, **changes: Any) -> None:
        allowed = {
            "status",
            "spent",
            "error",
            "waiting_for",
            "started_at",
            "finished_at",
            "project_id",
            "session_id",
            "task_id",
            "handback",
        }
        assert set(changes) <= allowed, sorted(set(changes) - allowed)
        sets = ", ".join(
            f"{k} = cast(:{k} as jsonb)" if k in INCUBATION_JSON else f"{k} = :{k}"
            for k in changes
        )
        await self.session.execute(
            text(
                f"update workbench_incubations set {sets}"
                " where incubation_id = :incubation_id and status in ('queued','running')"
            ),
            {
                **{
                    k: (_j(v) if k in INCUBATION_JSON and v is not None else v)
                    for k, v in changes.items()
                },
                "incubation_id": incubation_id,
            },
        )

    # ---------- 委托钉住的数据（SDD 0042 第五节）----------
    async def pin_task_data(
        self, task_id: str, items: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """钉进委托；运行中追加的（第四版 request_data 补齐后）接在已有的后面。"""
        r = await self.session.execute(
            text(
                "select coalesce(max(position) + 1, 0) from workbench_task_data"
                " where task_id = :t"
            ),
            {"t": task_id},
        )
        start = int(r.scalar_one())
        for position, item in enumerate(items, start=start):
            await self.session.execute(
                text(
                    """insert into workbench_task_data
                       (dataset_id, task_id, position, slot, source, item_id, grant_id,
                        grant_kind, name, media_type, size_bytes, sha256,
                        version_no, rendition_kind, rendition_no, rendition_sha256,
                        basis, basis_ref)
                       values (:d, :t, :p, :slot, :src, :item, :grant, :kind, :n,
                               :m, :b, :h, :vn, :rk, :rn, :rh, :basis, :bref)"""
                ),
                {
                    "vn": item.get("version_no"),
                    "rk": item.get("rendition_kind"),
                    "rn": item.get("rendition_no"),
                    "rh": item.get("rendition_sha256"),
                    "basis": item.get("basis"),
                    "bref": item.get("basis_ref"),
                    "d": item.get("dataset_id") or uuid.uuid4(),
                    "kind": item.get("grant_kind") or "delegation",
                    "t": task_id,
                    "p": position,
                    "slot": item.get("slot"),
                    "src": item["source"],
                    "item": item.get("item_id"),
                    "grant": item.get("grant_id"),
                    "n": item["name"],
                    "m": item["media_type"],
                    "b": int(item["size_bytes"]),
                    "h": item["sha256"],
                },
            )
        return await self.list_task_data(task_id)

    async def list_task_data(self, task_id: str) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                """select * from workbench_task_data where task_id = :t
                   order by position"""
            ),
            {"t": task_id},
        )
        return [dict(m) for m in r.mappings().all()]

    async def runs_to_release(self, *, limit: int = 50) -> list[dict[str, Any]]:
        rows = await self.session.execute(
            text(f"""select r.task_id, r.grant_ref
                from workbench_task_resolution r, workbench_tasks t, workbench_sessions s
                where {_RELEASE_DUE}
                order by r.release_attempts, r.updated_at, r.task_id limit :n"""),
            {"n": limit},
        )
        return [{"task_id": str(r.task_id), "grant_ref": r.grant_ref} for r in rows]

    async def claim_run_release(self, task_id: str, ref: str) -> int | None:
        """Use the resolution lease so renewal and handback cannot own the same run."""
        return await self.session.scalar(
            text(f"""
            update workbench_task_resolution r
            set checking_until=now()+interval '2 minutes', release_note='pending',
                release_attempts=release_attempts+1
            from workbench_tasks t, workbench_sessions s
            where r.task_id=:task and r.grant_ref=:ref and {_RELEASE_DUE}
            returning r.release_attempts
        """),
            {"task": task_id, "ref": ref},
        )

    async def finish_run_release(
        self, task_id: str, ref: str, generation: int, outcome: str
    ) -> bool:
        if outcome not in {"released", "unknown", "ref_invalid"}:
            raise ValueError("Invalid release outcome")
        saved = await self.session.scalar(
            text("""
            update workbench_task_resolution
            set checking_until=null, release_note=nullif(:outcome,'released'),
                grants_released_at=case when :outcome='released' then now() end
            where task_id=:task and grant_ref=:ref and release_attempts=:generation
              and release_note='pending' and grants_released_at is null
            returning task_id"""),
            {"outcome": outcome, "task": task_id, "ref": ref, "generation": generation},
        )
        if not saved or outcome != "released":
            return False
        await self.session.execute(
            text("""
            update workbench_task_data set grant_released_at=now()
            where task_id=:task and grant_id is not null and grant_released_at is null
              and grant_kind='delegation'"""),
            {"task": task_id},
        )
        return True

    async def mark_grant_released(self, grant_id: str) -> None:
        """一条授权交还了（取消测试时交还用例委托凭的测试授权）。"""
        await self.session.execute(
            text(
                """update workbench_task_data set grant_released_at = now()
                   where grant_id = :g and grant_released_at is null"""
            ),
            {"g": grant_id},
        )

    async def add_task_outputs(
        self, task_id: str, *, run_ref: str, files: dict[str, str | None]
    ) -> None:
        """files：成稿路径 → 验收认下时那份的 sha256（没记下是 None）。"""
        for path, sha256 in files.items():
            await self.session.execute(
                text(
                    """insert into workbench_task_outputs
                       (task_id, run_ref, path, accepted_sha256)
                       values (:t, :r, :p, :h) on conflict do nothing"""
                ),
                {"t": task_id, "r": run_ref, "p": path, "h": sha256},
            )

    async def due_task_outputs(
        self, now: datetime, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                f"""select o.*, t.owner_actor_id, t.session_id, t.profile_id,
                          t.profile_version, t.pack_source,
                          t.created_at as task_created_at,
                          t.updated_at as task_updated_at
                   from workbench_task_outputs o
                   join workbench_tasks t on t.id = o.task_id
                   where o.status = 'pending' and o.next_try_at <= :now
                     and t.state = 'SUCCEEDED' and not {_retired_task("t")}
                   order by o.next_try_at limit :n"""
            ),
            {"now": now, "n": limit},
        )
        return [dict(m) for m in r.mappings().all()]

    async def list_task_outputs(self, task_id: str) -> list[dict[str, Any]]:
        """这件委托的成稿写进 knowbase 的账（委托页显示没存进去的原因）。"""
        r = await self.session.execute(
            text(
                """select path, status, last_error, material_id, written_at,
                          accepted_sha256
                   from workbench_task_outputs where task_id = :t order by path"""
            ),
            {"t": task_id},
        )
        return [dict(m) for m in r.mappings().all()]

    async def update_task_output(self, output_id: str, **fields: Any) -> None:
        allowed = {
            "status",
            "attempts",
            "next_try_at",
            "last_error",
            "material_id",
            "version_no",
            "sha256",
            "written_at",
        }
        assert set(fields) <= allowed, set(fields) - allowed
        sets = ", ".join(f"{name} = :{name}" for name in fields)
        await self.session.execute(
            text(f"update workbench_task_outputs set {sets} where id = :id"),
            {**fields, "id": output_id},
        )

    # ---------- 第四版：解析清单、等数据（SDD 0043 第三节）----------
    async def insert_task_resolution(self, row: dict[str, Any]) -> None:
        await self.session.execute(
            text(
                """insert into workbench_task_resolution
                   (task_id, resolution_id, revision, consumer, params, grant_ref,
                    confirmation_id, demand_id, picks, dropped, status, detail,
                    next_check_at, deadline)
                   values (:t, :rid, :rev, :c, cast(:params as jsonb), :ref, :conf,
                           :dem, cast(:picks as jsonb), cast(:dropped as jsonb), :st,
                           cast(:detail as jsonb), :nca, :dl)"""
            ),
            {
                "t": row["task_id"],
                "rid": row["resolution_id"],
                # 测试委托在第 0 步时没有 knowbase 的清单（SDD 0046 第三节）
                "rev": None if row["revision"] is None else int(row["revision"]),
                "c": row["consumer"],
                "params": json.dumps(row["params"], ensure_ascii=False),
                "ref": row["grant_ref"],
                "conf": row.get("confirmation_id"),
                "dem": row.get("demand_id"),
                "picks": json.dumps(row.get("picks") or {}, ensure_ascii=False),
                "dropped": json.dumps(row.get("dropped") or [], ensure_ascii=False),
                "st": row["status"],
                "detail": json.dumps(row.get("detail") or {}, ensure_ascii=False),
                "nca": row.get("next_check_at"),
                "dl": row.get("deadline"),
            },
        )

    async def get_task_resolution(
        self, task_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                "select * from workbench_task_resolution where task_id = :t"
                + (" for update" if for_update else "")
            ),
            {"t": task_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def update_task_resolution(self, task_id: str, **fields: Any) -> None:
        allowed = {
            "revision",
            "status",
            "detail",
            "next_check_at",
            "checks",
            "demand_id",
            "confirmation_id",
            "deadline",
            "checking_until",
        }
        assert set(fields) <= allowed, set(fields) - allowed
        sets, values = [], {"t": task_id}
        for name, value in fields.items():
            if name == "detail":
                sets.append("detail = cast(:detail as jsonb)")
                values["detail"] = json.dumps(value, ensure_ascii=False, default=str)
            else:
                sets.append(f"{name} = :{name}")
                values[name] = value
        await self.session.execute(
            text(
                f"update workbench_task_resolution set {', '.join(sets)},"
                " updated_at = now() where task_id = :t"
            ),
            values,
        )

    async def due_task_resolutions(
        self, now: datetime, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        """等数据、到了该查的时候的那几件（含委托已经结束的：要取消需求单）。"""
        r = await self.session.execute(
            text(
                f"""select r.*, t.state as task_state, t.owner_actor_id
                   from workbench_task_resolution r
                   join workbench_tasks t on t.id = r.task_id
                   where {_SUPPLY_WAITING} and r.next_check_at <= :now
                     and (r.checking_until is null or r.checking_until <= :now)
                   order by r.next_check_at limit :n"""
            ),
            {"now": now, "n": limit},
        )
        return [dict(m) for m in r.mappings().all()]

    async def claim_demand_resolutions(
        self, demand_id: str, *, owner_subject: str, now: datetime, until: datetime
    ) -> list[dict[str, Any]]:
        """推送来了：把等这张单子、眼下没人在查的几件领下来（领用期限 checking_until）。"""
        r = await self.session.execute(
            text(
                f"""update workbench_task_resolution r
                   set checking_until = :until, status = 'waiting', updated_at = now()
                   from workbench_tasks t, auth_user u
                   where t.id = r.task_id and u.id = t.owner_actor_id
                     and r.demand_id = :d and {_SUPPLY_WAITING}
                     and (r.checking_until is null or r.checking_until <= :now)
                     and u.subject = :owner
                   returning r.*, t.state as task_state, t.owner_actor_id"""
            ),
            {"d": demand_id, "owner": owner_subject, "now": now, "until": until},
        )
        return [dict(m) for m in r.mappings().all()]

    async def release_resolution_claim(self, task_id: str, until: datetime) -> None:
        """只放开自己领的那一次：期限值对得上才清（过期后别人再领的不碰）。"""
        await self.session.execute(
            text(
                """update workbench_task_resolution set checking_until = null
                   where task_id = :t and checking_until = :mine"""
            ),
            {"t": task_id, "mine": until},
        )

    async def claim_task_resolution(
        self, task_id: str, *, now: datetime, until: datetime
    ) -> dict[str, Any] | None:
        """到点查的线领一件：还在等、眼下没人在查才领得到（推送那边领着就让开）。"""
        r = await self.session.execute(
            text(
                f"""update workbench_task_resolution r
                   set checking_until = :until, status = 'waiting', updated_at = now()
                   from workbench_tasks t
                   where t.id = r.task_id and r.task_id = :t and {_SUPPLY_WAITING}
                     and (r.checking_until is null or r.checking_until <= :now)
                   returning r.*, t.state as task_state, t.owner_actor_id"""
            ),
            {"t": task_id, "now": now, "until": until},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def subject_of_actor(self, actor_id: str) -> str | None:
        r = await self.session.execute(
            text("select subject from auth_user where id = :a"), {"a": actor_id}
        )
        row = r.first()
        return str(row[0]) if row else None

    async def set_knowbase_session(
        self, session_id: str, knowbase_session_id: str, expires_at: datetime
    ) -> None:
        await self.session.execute(
            text(
                """update workbench_sessions set knowbase_session_id = :k,
                   knowbase_session_expires_at = :e where id = :s"""
            ),
            {"s": session_id, "k": knowbase_session_id, "e": expires_at},
        )

    async def list_test_cases(
        self, run_id: str, *, case_id: str | None = None
    ) -> list[dict[str, Any]]:
        predicate = " AND case_id=:case_id" if case_id is not None else ""
        # 不带 outputs：每条最多 2 MB，推进器每 5 秒、knowlab 每次刷新都走这里（审读 10-19）
        r = await self.session.execute(
            text(
                """select run_id, case_id, position, project_id, session_id, task_id,
                          result, waiting_since, waited_seconds,
                          partial_delivery->'report' as branch_report
                   from workbench_test_cases where run_id = :r"""
                + predicate
                + " order by position"
            ),
            {"r": run_id, "case_id": case_id},
        )
        return [dict(m) for m in r.mappings().all()]

    async def get_test_case_outputs(
        self, run_id: str, case_id: str
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                """select outputs from workbench_test_cases
                   where run_id = :r and case_id = :c"""
            ),
            {"r": run_id, "c": case_id},
        )
        return r.scalar_one_or_none()

    async def test_branch_delivery(self, run_id: str, case_id: str, step: str):
        result = await self.session.execute(
            text("""SELECT result->>'task_id' AS task_id, result->>'outcome' AS outcome,
                           partial_delivery->'report' AS report,
                           partial_delivery->'outputs'->cast(:step AS text) AS outputs,
                           partial_delivery->'receipts'->>cast(:step AS text) AS received_at,
                           partial_delivery->'reviews'->cast(:step AS text) AS review
                    FROM workbench_test_cases WHERE run_id=:run AND case_id=:case"""),
            {"run": run_id, "case": case_id, "step": step},
        )
        return result.mappings().first()

    async def sealed_step_outputs(self, owner, run_id, case_id, repetition, step):
        # Project only the accepted slot's output from the immutable execution evidence.
        result = await self.session.execute(
            text("""SELECT item->'outputs'
                    FROM workbench_formal_validations v
                    CROSS JOIN LATERAL jsonb_array_elements(v.execution_evidence->'cases') c
                    CROSS JOIN LATERAL jsonb_array_elements(c->'steps') item
                    WHERE v.owner_actor_id=:owner AND v.run_id=:run
                    AND c->>'validated'='true' AND c#>>'{result,case_id}'=:case
                    AND c#>>'{result,repetition}'=:rep AND item->>'slot'=:step"""),
            {
                "owner": owner,
                "run": run_id,
                "case": case_id,
                "rep": str(repetition),
                "step": step,
            },
        )
        return result.scalar_one_or_none()

    async def sealed_artifact_model(self, owner, run, case, repetition, step, artifact):
        # Only schema-checked, sealed instruction evidence for this very artifact.
        row = await self.session.execute(
            text("""
            SELECT item#>>'{governance,instruction,quote,provider}' AS provider,
                   item#>>'{governance,instruction,usage,model}' AS model
            FROM workbench_formal_validations v
            CROSS JOIN LATERAL jsonb_array_elements(v.execution_evidence->'cases') c
            CROSS JOIN LATERAL jsonb_array_elements(c->'steps') item
            WHERE v.owner_actor_id=:owner AND v.run_id=:run AND c->>'validated'='true'
              AND c#>>'{result,case_id}'=:case AND c#>>'{result,repetition}'=:rep
              AND item->>'slot'=:step AND item#>>'{artifact,id}'=:artifact
              AND item#>>'{artifact,version}'=:version AND item#>>'{artifact,digest}'=:digest
              AND item#>>'{governance,instruction,usage,model}'=item#>>'{governance,instruction,quote,model}'
        """),
            {
                "owner": owner,
                "run": run,
                "case": case,
                "rep": str(repetition),
                "step": step,
                "artifact": str(artifact["id"]),
                "version": str(artifact["version"]),
                "digest": artifact["digest"],
            },
        )
        model = row.mappings().one_or_none()
        return dict(model) if model else None

    async def save_branch_review(self, run_id, case_id, step, review):
        # The caller holds the run lock and has compared the previous draft digest.
        await self.session.execute(
            text("""UPDATE workbench_test_cases SET partial_delivery = jsonb_set(
                         partial_delivery, '{reviews}',
                         coalesce(partial_delivery->'reviews', '{}'::jsonb)
                         || jsonb_build_object(cast(:step AS text), cast(:review AS jsonb)))
                    WHERE run_id=:run AND case_id=:case"""),
            {"run": run_id, "case": case_id, "step": step, "review": _j(review)},
        )

    async def receive_test_branch(
        self, run_id: str, case_id: str, step: str, timestamp: str
    ):
        # FormalExecutions holds the run row lock throughout receipt creation.
        await self.session.execute(
            text("""UPDATE workbench_test_cases SET partial_delivery = jsonb_set(
                        jsonb_set(partial_delivery, ARRAY['receipts', cast(:step AS text)],
                                  to_jsonb(cast(:stamp AS text))),
                        '{report,received}', (partial_delivery#>'{report,received}') ||
                                             jsonb_build_array(cast(:step AS text)))
                    WHERE run_id=:run AND case_id=:case"""),
            {"run": run_id, "case": case_id, "step": step, "stamp": timestamp},
        )

    async def update_test_case(self, run_id: str, case_id: str, **changes: Any) -> None:
        allowed = {
            "project_id",
            "session_id",
            "task_id",
            "result",
            "outputs",
            "partial_delivery",
            "waiting_since",
            "waited_seconds",
        }
        assert set(changes) <= allowed, sorted(set(changes) - allowed)
        json_columns = ("result", "outputs", "partial_delivery")
        sets = ", ".join(
            f"{k} = cast(:{k} as jsonb)" if k in json_columns else f"{k} = :{k}"
            for k in changes
        )
        params = {
            k: (_j(v) if k in json_columns and v is not None else v)
            for k, v in changes.items()
        }
        await self.session.execute(
            text(
                f"update workbench_test_cases set {sets}"
                " where run_id = :run_id and case_id = :case_id"
            ),
            {**params, "run_id": run_id, "case_id": case_id},
        )

    async def get_test_answer(
        self, run_id: str, question_id: str
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                """select * from workbench_test_answers
                   where run_id = :r and question_id = :q"""
            ),
            {"r": run_id, "q": question_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def insert_test_answer(
        self, run_id: str, question_id: str, answer: dict[str, Any], answered_by: str
    ) -> None:
        await self.session.execute(
            text(
                """insert into workbench_test_answers
                   (run_id, question_id, answer, answered_by)
                   values (:r, :q, cast(:a as jsonb), :b)"""
            ),
            {"r": run_id, "q": question_id, "a": _j(answer), "b": answered_by},
        )

    async def expired_test_runs(self, now: Any) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                """select * from workbench_test_runs
                   where cleanup_after is not null and cleanup_after <= :n"""
            ),
            {"n": now},
        )
        return [dict(m) for m in r.mappings().all()]

    async def _purge_trial_session(self, run_id: str, session_id: str) -> None:
        from app.infrastructure.workbench.trial_retention import seal_trial

        await seal_trial(self.session, run_id, session_id)
        params = {"s": session_id}
        await self.session.execute(
            text("update workbench_sessions set active_task_id = null where id = :s"),
            params,
        )
        for table in (
            # Authority references calls; calls reference Tasks and Attempts.
            # Delete the whole session call tree in one statement so its parent
            # links remain valid until PostgreSQL checks the statement boundary.
            "workbench_method_authorizations",
            "workbench_calls",
            "workbench_native_grants",
            "workbench_approval_log",
            "workbench_tool_grants",
            "workbench_commands",
            "workbench_tasks",
        ):
            await self.session.execute(
                text(f"delete from {table} where session_id = :s"), params
            )
        await self.session.execute(
            text("delete from workbench_sessions where id = :s"), params
        )

    async def clear_test_outputs(self, finished_before: Any) -> None:
        await self.session.execute(
            text(
                """update workbench_test_cases set outputs = null
                   where outputs is not null and run_id in (
                     select run_id from workbench_test_runs
                     where finished_at is not null and finished_at < :b and cleanup_after is null)
                   and session_id is null and task_id is null
                   and retained_receipt is not null
                   and not exists (
                     select 1 from workbench_formal_methods m
                     join workbench_formal_validations v on v.run_id=m.run_id
                       and v.owner_actor_id=m.owner_actor_id
                     cross join lateral jsonb_array_elements(v.execution_evidence->'cases') c
                     where m.run_id::text=workbench_test_cases.run_id and c->>'validated'='true'
                       and c->>'outputs_digest' is not null and c->>'outputs' is null
                       and c->'result'->>'case_id' || ':' || (c->'result'->>'repetition')=workbench_test_cases.case_id
                   )"""
            ),
            {"b": finished_before},
        )

    async def purge_test_run(self, run_id: str) -> None:
        run = await self.get_test_run(run_id, for_update=True)
        if (
            run
            and (run.get("request") or {}).get("contract")
            == "knowlab/formal-method-execution/v1"
        ):
            owner = await self.actor_for_subject(run["owner_subject"])
            validation = await self.formal_validation(owner, run_id) if owner else None
            if not validation or validation.get("execution_evidence") is None:
                raise TestCleanupPending(
                    "Formal test evidence must be sealed before cleanup"
                )
            unsettled = await self.session.execute(
                text("""SELECT EXISTS (
                    SELECT 1 FROM workbench_test_cases c
                    JOIN workbench_budget_ledger h ON h.task_id=c.task_id
                    JOIN workbench_calls sc ON sc.id=h.script_call_id
                    WHERE c.run_id=:r AND h.entry='reserve'
                    AND (sc.detail ? 'script_cleanup_pending' OR NOT EXISTS (
                        SELECT 1 FROM workbench_budget_ledger d
                        WHERE d.script_call_id=h.script_call_id AND d.entry='consume')))"""),
                {"r": run_id},
            )
            if unsettled.scalar_one():
                raise TestCleanupPending(
                    "Script container usage and Job cleanup must be confirmed before purge"
                )
            attempts = await self.session.execute(
                text("""select a.refs, t.original_input
                        from workbench_test_cases c
                        join workbench_tasks t on t.id = c.task_id
                        join workbench_attempts a on a.task_id = t.id
                        where c.run_id = :r"""),
                {"r": run_id},
            )
            for attempt in attempts.mappings():
                refs = attempt["refs"] or {}
                if refs.get("instruction_quote") and (
                    (refs.get("instruction_unit") or {}).get("pending")
                    or refs.get("usage_pending")
                    or (
                        refs.get("instruction_request")
                        and not refs.get("instruction_usage")
                    )
                ):
                    raise TestCleanupPending(
                        "Instruction usage and unit cleanup must be confirmed before purge"
                    )
                probe = refs.get("formal_model_probe")
                context = (attempt["original_input"] or {}).get("client_context") or {}
                if probe and (
                    refs.get("usage_pending")
                    or context.get("turn_open")
                    or not (probe.get("not_started") or probe.get("stop_confirmed"))
                ):
                    raise TestCleanupPending(
                        "Model test usage and stopped execution must be confirmed before cleanup"
                    )
        if (
            not run
            or not run.get("finished_at")
            or run["status"] in ("accepted", "running", "waiting")
        ):
            raise TestCleanupPending("The trial is not finished")
        # Preserve the cost of historical timeouts before their task rows expire.
        await self.reconcile_test_run_spent(run_id)
        sessions = [
            str(s)
            for s in (
                await self.session.execute(
                    text(
                        """select session_id from workbench_test_cases
                           where run_id = :r and session_id is not null"""
                    ),
                    {"r": run_id},
                )
            ).scalars()
        ]
        for session_id in sessions:
            await self._purge_trial_session(run_id, session_id)
        # 每次测试一个项目（账 129）：到期一起收起，作者的项目列表不越积越长
        await self.session.execute(
            text(
                """update workbench_projects set archived_at = now()
                   where archived_at is null and id in (
                     select project_id from workbench_test_cases
                     where run_id = :r and project_id is not null)"""
            ),
            {"r": run_id},
        )
        await self.session.execute(
            text(
                """update workbench_test_cases set session_id = null, task_id = null
                   where run_id = :r"""
            ),
            {"r": run_id},
        )
        await self.session.execute(
            text(
                "update workbench_test_runs set cleanup_after = null where run_id = :r"
            ),
            {"r": run_id},
        )

    # ---------- user prefs / credentials（设置面） ----------
    async def collaboration_rules(self, owner_actor_id: str) -> CollaborationRules:
        return await active_rules(self.session, owner_actor_id)

    async def get_prefs(self, owner_actor_id: str) -> dict[str, Any]:
        r = await self.session.execute(
            text(
                "select revision, approval_policy, role_bindings, reviewer, updated_at from workbench_user_prefs where owner_actor_id = :o"
            ),
            {"o": owner_actor_id},
        )
        row = r.mappings().first()
        if row is None:
            return {
                "revision": 0,
                "approval_policy": "on-request",
                "role_bindings": {},
                "reviewer": None,
                "updated_at": None,
            }
        return dict(row)

    # ---- 长期记忆（0019 §四）----
    async def list_memories(
        self, owner_actor_id: str, *, enabled_only: bool = False
    ) -> list[dict[str, Any]]:
        sql = (
            "select id, kind, text, source, enabled, created_at, updated_at from workbench_memories "
            "where owner_actor_id = :o"
            + (" and enabled" if enabled_only else "")
            + " order by created_at, id"
        )
        r = await self.session.execute(text(sql), {"o": owner_actor_id})
        return [{**dict(m), "id": str(m["id"])} for m in r.mappings().all()]

    async def insert_memory(
        self, *, owner_actor_id: str, kind: str, text: str, source: dict | None
    ) -> dict[str, Any]:
        r = await self.session.execute(
            sa_text(
                """insert into workbench_memories (owner_actor_id, kind, text, source)
                   values (:o, :k, :t, cast(:s as jsonb))
                   returning id, kind, text, source, enabled, created_at, updated_at"""
            ),
            {
                "o": owner_actor_id,
                "k": kind,
                "t": text,
                "s": _j(source) if source is not None else None,
            },
        )
        m = r.mappings().one()
        return {**dict(m), "id": str(m["id"])}

    async def update_memory(
        self,
        memory_id: str,
        *,
        owner_actor_id: str,
        text: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        sets = ["updated_at = now()"]
        params: dict[str, Any] = {"i": memory_id, "o": owner_actor_id}
        if text is not None:
            sets.append("text = :t")
            params["t"] = text
        if enabled is not None:
            sets.append("enabled = :e")
            params["e"] = enabled
        r = await self.session.execute(
            sa_text(
                f"update workbench_memories set {', '.join(sets)} where id = :i and owner_actor_id = :o "
                "returning id, kind, text, source, enabled, created_at, updated_at"
            ),
            params,
        )
        m = r.mappings().first()
        return {**dict(m), "id": str(m["id"])} if m else None

    async def delete_memory(self, memory_id: str, *, owner_actor_id: str) -> bool:
        r = await self.session.execute(
            sa_text(
                "delete from workbench_memories where id = :i and owner_actor_id = :o"
            ),
            {"i": memory_id, "o": owner_actor_id},
        )
        return (cast(CursorResult[Any], r).rowcount or 0) > 0

    async def clear_memories(self, owner_actor_id: str) -> int:
        r = await self.session.execute(
            sa_text("delete from workbench_memories where owner_actor_id = :o"),
            {"o": owner_actor_id},
        )
        return int(cast(CursorResult[Any], r).rowcount or 0)

    async def lock_preferences(self, owner: str) -> None:
        await lock_model_identity(self.session, owner)

    async def preference_receipt(
        self, owner: str, operation: uuid.UUID
    ) -> dict[str, Any]:
        result = (
            (
                await self.session.execute(
                    text("""
            SELECT operation,revision,at,role_bindings,approval_policy,reviewer
            FROM workbench_preference_receipts WHERE owner_actor_id=:o AND operation=:op
        """),
                    dict(o=owner, op=operation),
                )
            )
            .mappings()
            .one_or_none()
        )
        if not result:
            raise NotFound("Preference receipt unavailable")
        return dict(result)

    async def record_preferences(
        self,
        owner: str,
        *,
        operation: uuid.UUID,
        expected_revision: int,
        policy: str,
        bindings: dict[str, Any],
        reviewer: dict | None,
    ) -> dict[str, Any]:
        await self.lock_preferences(owner)
        args = dict(
            o=owner,
            op=operation,
            rev=expected_revision,
            policy=policy,
            roles=_j(bindings),
            reviewer=_j(reviewer) if reviewer else None,
        )
        if await self.session.scalar(
            text(
                "SELECT 1 FROM workbench_preference_receipts WHERE owner_actor_id=:o AND operation=:op"
            ),
            args,
        ):
            raise StaleStateVersion("Check the original preference receipt")
        # Save the complete, validated set. A cleared role must not reappear from an earlier patch.
        await self.session.execute(
            text("""
            INSERT INTO workbench_user_prefs(owner_actor_id) VALUES(:o)
            ON CONFLICT(owner_actor_id) DO NOTHING
        """),
            args,
        )
        result = await self.session.scalar(
            text("""
          WITH saved AS (
            UPDATE workbench_user_prefs SET approval_policy=:policy,
                role_bindings=CAST(:roles AS jsonb), reviewer=CAST(:reviewer AS jsonb),
                revision=revision+1,updated_at=clock_timestamp()
            WHERE owner_actor_id=:o AND revision=:rev
            RETURNING owner_actor_id,approval_policy,role_bindings,reviewer,revision,updated_at
          )
          INSERT INTO workbench_preference_receipts
            (owner_actor_id,approval_policy,role_bindings,reviewer,revision,at,operation)
          SELECT saved.*,:op FROM saved RETURNING revision
        """),
            args,
        )
        if result is None:
            raise StaleStateVersion("Preferences changed")
        return await self.preference_receipt(owner, operation)

    async def lock_active_credential(
        self, owner_actor_id: str, credential_id: str
    ) -> bool:
        value = await self.session.scalar(
            text(
                "select id from workbench_credentials where owner_actor_id = :owner and id = :id and status = 'active' for share"
            ),
            {"owner": owner_actor_id, "id": credential_id},
        )
        return value is not None

    # ---------- relay identity (0004 动态登记) ----------
    @asynccontextmanager
    async def relay_identity_operation(
        self, owner_actor_id: str, *, limit_new_sandboxes: bool = False
    ):
        # Separate connection: identity records must commit before external side effects,
        # while the operation lock survives those commits. Transaction end releases the
        # advisory lock even on cancellation; no session lock can leak into the pool.
        engine = self.session.bind
        if not isinstance(engine, AsyncEngine):
            raise RuntimeError("identity operation requires an engine-bound session")
        async with engine.begin() as guard:
            await lock_model_identity(guard, owner_actor_id)
            if limit_new_sandboxes:
                # Existing owners can update independently. New allocations hold the
                # shared guard until the provisioned row commits, including the
                # external request. Avoid blocking other pool users while waiting.
                admitted = await guard.scalar(
                    text("""SELECT CASE WHEN EXISTS (
                        SELECT 1 FROM workbench_sandboxes
                        WHERE owner_actor_id = :owner AND provisioned AND status <> 'deleted'
                    ) THEN true ELSE pg_try_advisory_xact_lock(
                        hashtextextended('workbench-sandbox-capacity', 0)) END"""),
                    {"owner": owner_actor_id},
                )
                if not admitted:
                    raise RelayIdentityBusy(
                        "A sandbox allocation is in progress; retry"
                    )
            yield

    async def create_agent_pairing(
        self, row: dict[str, Any], *, pending_limit: int = 500
    ) -> bool:
        """Reserve global pending capacity and insert without exposing code collisions."""
        await self.session.execute(
            text(
                "select pg_advisory_xact_lock(hashtextextended('agent-pairing-pending-cap', 0))"
            )
        )
        await self.session.execute(
            text("""update workbench_agent_pairings set status='expired', token_ciphertext=null
                   where status in ('pending','approved') and expires_at <= now()""")
        )
        pending = int(
            await self.session.scalar(
                text(
                    "select count(*) from workbench_agent_pairings where status='pending'"
                )
            )
        )
        if pending >= pending_limit:
            return False
        result = await self.session.execute(
            text("""insert into workbench_agent_pairings
                 (id,code_hash,device_secret_hash,machine_name,os,agent_version,codex_version,source_ip,status,expires_at)
                 values (cast(:id as uuid),:code_hash,:device_secret_hash,:machine_name,:os,:agent_version,:codex_version,:source_ip,'pending',:expires_at)
                 on conflict (code_hash) do nothing returning id"""),
            row,
        )
        return result.first() is not None

    async def get_agent_pairing(
        self, pairing_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                "select * from workbench_agent_pairings where id=cast(:id as uuid)"
                + (" for update" if for_update else "")
            ),
            {"id": pairing_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def get_pending_agent_pairing_by_code(
        self, code_hash: str, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                "select * from workbench_agent_pairings where code_hash=:hash and status='pending' and expires_at>now()"
                + (" for update" if for_update else "")
            ),
            {"hash": code_hash},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def update_agent_pairing(
        self, pairing_id: str, *, expected_status: str, **fields: Any
    ) -> bool:
        allowed = {
            "status",
            "owner_actor_id",
            "relay_user",
            "relay_url",
            "agent_token_expires_at",
            "token_ciphertext",
            "decided_at",
            "delivered_at",
            "attempts",
            "last_polled_at",
        }
        if not fields or set(fields) - allowed:
            raise ValueError("invalid agent pairing update fields")
        assignments = ",".join(f"{name}=:{name}" for name in fields)
        values = dict(fields) | {"id": pairing_id, "expected_status": expected_status}
        result = await self.session.execute(
            text(
                f"update workbench_agent_pairings set {assignments} where id=cast(:id as uuid) and status=:expected_status"
            ),
            values,
        )
        return int(getattr(result, "rowcount", 0)) == 1

    async def mark_agent_pairing_delivered(
        self, pairing_id: str
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text("""with approved as (
                     select id, relay_user, relay_url, agent_token_expires_at,
                            token_ciphertext, owner_actor_id
                     from workbench_agent_pairings
                     where id=cast(:id as uuid) and status='approved'
                       and token_ciphertext is not null
                     for update
                   ), delivered as (
                     update workbench_agent_pairings as pairing
                     set status='delivered', token_ciphertext=null, delivered_at=now()
                     from approved
                     where pairing.id=approved.id and pairing.status='approved'
                     returning approved.relay_user, approved.relay_url,
                               approved.agent_token_expires_at,
                               approved.token_ciphertext, approved.owner_actor_id
                   )
                   select * from delivered"""),
            {"id": pairing_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def current_online_environment(
        self, owner_actor_id: str
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text("""select id,name,last_seen_at from workbench_environments where owner_actor_id=cast(:owner as uuid)
                   and status='online' order by last_seen_at desc nulls last,updated_at desc limit 1"""),
            {"owner": owner_actor_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def append_agent_audit_event(
        self,
        *,
        owner_actor_id: str,
        event_type: str,
        pairing_id: str,
        metadata: dict[str, Any],
    ) -> None:
        await self.session.execute(
            text("""insert into workbench_agent_audit_events (id,owner_actor_id,event_type,pairing_id,metadata)
                   values (cast(:id as uuid),cast(:owner as uuid),:event_type,cast(:pairing as uuid),cast(:metadata as jsonb))"""),
            {
                "id": str(uuid.uuid4()),
                "owner": owner_actor_id,
                "event_type": event_type,
                "pairing": pairing_id,
                "metadata": _j(metadata),
            },
        )

    async def create_agent_install_credential(
        self,
        *,
        owner_actor_id: str,
        token_hash: str,
        expires_at,
        release_snapshot: dict[str, Any],
    ) -> None:
        await self.session.execute(
            text("""insert into workbench_agent_install_credentials (id,owner_actor_id,token_hash,expires_at,release_snapshot)
                   values (cast(:id as uuid),cast(:owner as uuid),:hash,:expires_at,cast(:snapshot as jsonb))"""),
            {
                "id": str(uuid.uuid4()),
                "owner": owner_actor_id,
                "hash": token_hash,
                "snapshot": json.dumps(release_snapshot),
                "expires_at": expires_at,
            },
        )

    async def agent_install_release(
        self, token_hash: str, *, now
    ) -> dict[str, Any] | None:
        return await self.session.scalar(
            text("""select release_snapshot from workbench_agent_install_credentials
             where token_hash=:hash and expires_at>:now and use_count<5"""),
            {"hash": token_hash, "now": now},
        )

    async def consume_agent_install_credential(
        self, token_hash: str, *, now
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text("""update workbench_agent_install_credentials set use_count=use_count+1
                   where token_hash=:hash and expires_at>:now and use_count<5
                   returning owner_actor_id,expires_at,use_count"""),
            {"hash": token_hash, "now": now},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def cleanup_agent_onboarding(self, *, now) -> dict[str, int]:
        expired = await self.session.execute(
            text("""update workbench_agent_pairings set status='expired',token_ciphertext=null
                   where status in ('pending','approved') and expires_at<=:now returning id"""),
            {"now": now},
        )
        credentials = await self.session.execute(
            text(
                "delete from workbench_agent_install_credentials where expires_at<=:now returning id"
            ),
            {"now": now},
        )
        return {
            "pairings": len(expired.all()),
            "install_credentials": len(credentials.all()),
        }

    async def get_relay_identity(self, owner_actor_id: str) -> dict[str, Any] | None:
        r = await self.session.execute(
            text("select * from workbench_relay_identities where owner_actor_id = :o"),
            {"o": owner_actor_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def put_relay_identity(
        self,
        owner_actor_id: str,
        *,
        relay_user: str,
        agent_token_ciphertext: str,
        sandbox_token_ciphertext: str,
    ) -> None:
        await self.session.execute(
            text(
                """insert into workbench_relay_identities (owner_actor_id, relay_user, agent_token_ciphertext, sandbox_token_ciphertext)
                   values (:o, :u, :a, :s)
                   on conflict (owner_actor_id) do update set agent_token_ciphertext = excluded.agent_token_ciphertext,
                     sandbox_token_ciphertext = excluded.sandbox_token_ciphertext"""
            ),
            {
                "o": owner_actor_id,
                "u": relay_user,
                "a": agent_token_ciphertext,
                "s": sandbox_token_ciphertext,
            },
        )

    async def mark_relay_registered(self, owner_actor_id: str) -> None:
        await self.session.execute(
            text(
                "update workbench_relay_identities set registered_at = now() where owner_actor_id = :o"
            ),
            {"o": owner_actor_id},
        )

    async def count_live_provisioned_sandboxes(self) -> int:
        """F-SBX-08：按需拉起、且没回收的沙箱数（全体用户）。"""
        r = await self.session.execute(
            text(
                "select count(*) from workbench_sandboxes where provisioned = true and status <> 'deleted'"
            )
        )
        return int(r.scalar_one())

    async def has_live_provisioned_sandbox(self, owner_actor_id: str) -> bool:
        r = await self.session.execute(
            text(
                "select 1 from workbench_sandboxes where owner_actor_id = :o and provisioned = true and status <> 'deleted' limit 1"
            ),
            {"o": owner_actor_id},
        )
        return r.first() is not None

    async def _retire_sandbox_channel(self, sandbox_id: str) -> None:
        # The sandbox id survives replacement. Expire the lease in the same
        # transaction so a live client cannot carry commands to the old host.
        await self.session.execute(
            text("""UPDATE workbench_sandbox_leases
                    SET expires_at=clock_timestamp(), updated_at=clock_timestamp()
                    WHERE sandbox_id=:sb AND expires_at>clock_timestamp()"""),
            {"sb": sandbox_id},
        )

    async def upsert_provisioned_sandbox(
        self,
        *,
        owner_actor_id: str,
        app_server_url: str,
        token_ref: str,
        codex_version: str | None,
        relay_user: str,
        status: str,
        model_credential_id: str | None = None,
    ) -> str:
        r = await self.session.execute(
            text(
                """SELECT id, app_server_url, token_ref, codex_version, model_credential_id,
                          relay_user, status FROM workbench_sandboxes
                    WHERE owner_actor_id=:o AND provisioned ORDER BY created_at LIMIT 1 FOR UPDATE"""
            ),
            {"o": owner_actor_id},
        )
        row = r.mappings().first()
        if row:
            sb_id = str(row["id"])
            if (
                status != "ready"
                or row["status"] != "ready"
                or row["app_server_url"] != app_server_url
                or row["token_ref"] != token_ref
                or row["codex_version"] != codex_version
                or row["relay_user"] != relay_user
                or str(row["model_credential_id"]) != str(model_credential_id)
            ):
                await self._retire_sandbox_channel(sb_id)
            await self.session.execute(
                text(
                    """update workbench_sandboxes set app_server_url = :url, token_ref = :ref, codex_version = :cv,
                       model_credential_id = :cred, relay_user = :ru, status = :st, provision_revision = gen_random_uuid(), updated_at = now() where id = :id"""
                ),
                {
                    "url": app_server_url,
                    "ref": token_ref,
                    "cv": codex_version,
                    "ru": relay_user,
                    "st": status,
                    "cred": model_credential_id,
                    "id": sb_id,
                },
            )
            return sb_id
        sb_id = str(uuid.uuid4())
        await self.session.execute(
            text(
                """insert into workbench_sandboxes (id, owner_actor_id, app_server_url, token_ref, codex_version, status, relay_user, provisioned, model_credential_id)
                   values (:id, :o, :url, :ref, :cv, :st, :ru, true, :cred)"""
            ),
            {
                "id": sb_id,
                "cred": model_credential_id,
                "o": owner_actor_id,
                "url": app_server_url,
                "ref": token_ref,
                "cv": codex_version,
                "st": status,
                "ru": relay_user,
            },
        )
        return sb_id

    async def set_sandbox_status(
        self,
        sandbox_id: str,
        status: str,
        *,
        revision: str,
        previous: str | None = None,
    ) -> None:
        changed = await self.session.scalar(
            text(
                "update workbench_sandboxes set status = :s, updated_at = now() where id = :id "
                "and provision_revision = :revision and (cast(:previous as text) is null or status=:previous) "
                "and status<>:s returning id"
            ),
            {"s": status, "id": sandbox_id, "revision": revision, "previous": previous},
        )
        if changed:
            await self._retire_sandbox_channel(sandbox_id)

    async def instruction_credential(self, owner, credential_id, sandbox_id):
        row = await self.session.execute(
            text("""
            SELECT id, provider, base_url, model_names, revision, ciphertext FROM workbench_credentials
            WHERE id=:id AND owner_actor_id=:owner AND status='active'
              AND (sandbox_id IS NULL OR sandbox_id=:sandbox) FOR SHARE
            """),
            {"id": credential_id, "owner": owner, "sandbox": sandbox_id},
        )
        credential = row.mappings().first()
        return dict(credential) if credential else None

    async def model_request_credential(
        self, owner: str, credential_id: str
    ) -> dict[str, Any] | None:
        # Lock against revocation until the request claim commits. Model secrets
        # stay in the sandbox and are never needed for a metering decision.
        result = await self.session.execute(
            text("""select id, provider, sandbox_id, base_url, model_names, revision from workbench_credentials
                    where owner_actor_id=:owner and status='active'
                    and id=cast(:cid as uuid) for share"""),
            {"owner": owner, "cid": credential_id},
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def active_credential(
        self, owner_actor_id: str, *, credential_id: str
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                """select id, provider, ciphertext, hint, base_url, sandbox_id,model_names from workbench_credentials
                   where owner_actor_id = :o and status = 'active'
                     and id=cast(:cid as uuid) FOR SHARE"""
            ),
            {"o": owner_actor_id, "cid": credential_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    # ---------- budget ----------
    async def ledger_append(
        self,
        *,
        task_id: str,
        attempt_id: str | None,
        entry: str,
        amount: Decimal,
        tokens: dict | None = None,
        note: str | None = None,
        actor_id: str | None = None,
        script_call_id: str | None = None,
        script_evidence: dict | None = None,
    ) -> None:
        await self.session.execute(
            text("""insert into workbench_budget_ledger (task_id, attempt_id, entry, amount, tokens, note, actor_id, script_call_id, script_evidence)
                    values (:t, :a, :e, :m, cast(:k as jsonb), :n, :by, :call, cast(:evidence as jsonb))"""),
            {
                "t": task_id,
                "a": attempt_id,
                "e": entry,
                "m": amount,
                "k": _j(tokens or {}),
                "n": note,
                "by": actor_id,
                "call": script_call_id,
                "evidence": _j(script_evidence)
                if script_evidence is not None
                else None,
            },
        )

        if script_call_id and script_evidence:
            if entry == "reserve" and script_evidence["payment"] == "simulation":
                await request_hold(self.session, script_call_id, script_evidence)
            if entry == "consume" and await outcome(
                self.session, script_call_id, script_evidence, amount
            ):
                await capture(self.session, script_call_id)

    async def script_budget_entries(self, call_id: str) -> dict:
        result = await self.session.execute(
            text(
                "SELECT task_id,attempt_id,entry,amount,script_evidence FROM workbench_budget_ledger WHERE script_call_id=:call"
            ),
            {"call": call_id},
        )
        return {row["entry"]: dict(row) for row in result.mappings()}

    async def ledger_list(self, task_id: str) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                "select * from workbench_budget_ledger where task_id = :t order by created_at, id"
            ),
            {"t": task_id},
        )
        return [dict(m) for m in r.mappings().all()]

    # ---------- approvals ----------
    async def reserve_native_grant(
        self, interaction_id: str, owner: str, scope: dict
    ) -> None:
        await self.session.execute(
            text("""insert into workbench_native_grants
                (id, granted_by, task_id, attempt_id, session_id, environment_id, scope)
                values (:id, :owner, :task_id, :attempt_id, :session_id, :environment_id, cast(:scope as jsonb))"""),
            {
                "id": interaction_id,
                "owner": owner,
                "scope": _j(scope),
                **{
                    k: scope[k]
                    for k in ("task_id", "attempt_id", "session_id", "environment_id")
                },
            },
        )

    async def matching_native_grant(self, owner: str, scope: dict) -> str | None:
        value = await self.session.scalar(
            text("""select id from workbench_native_grants
            where granted_by=:owner and task_id=:task and scope=cast(:scope as jsonb)
            and activated_at is not null and expired_at is null and revoked_at is null
            order by created_at,id limit 1 for update"""),
            {"owner": owner, "task": scope["task_id"], "scope": _j(scope)},
        )
        return str(value) if value else None

    async def native_grants(self, task_id: str, owner: str) -> list[dict]:
        rows = await self.session.execute(
            text("""select g.id,g.scope,g.created_at,g.activated_at,
            g.expired_at,g.revoked_at,a.request_id,a.summary->>'turnId' as turn_id,
            a.summary->>'itemId' as item_id, a.method
            from workbench_native_grants g join workbench_approval_log a on a.interaction_id=g.id
            where g.task_id=:task and g.granted_by=:owner and a.task_id=g.task_id
            order by g.created_at desc,g.id"""),
            {"task": task_id, "owner": owner},
        )
        return [dict(row) for row in rows.mappings()]

    async def revoke_native_grants(
        self, task_id: str, owner: str, ids: list[str]
    ) -> list[str]:
        # Revoke only the identifiers confirmed by this viewer, never later grants.
        rows = await self.session.execute(
            text("""update workbench_native_grants
            set revoked_at=clock_timestamp() where task_id=:task and granted_by=:owner
            and id=any(cast(:ids as uuid[])) and expired_at is null and revoked_at is null
            returning id"""),
            {"task": task_id, "owner": owner, "ids": ids},
        )
        return [str(row) for row in rows.scalars()]

    async def approval_receipt(
        self, interaction_id: str, owner: str
    ) -> dict[str, Any] | None:
        record = (
            (
                await self.session.execute(
                    text(f"""
        select c.id as call_id,c.status as call_state,a.sent_at,a.resolved_at,a.outcome,
               i.prompt->'subject'->>'approval_kind' as kind
          from workbench_interactions i
          join workbench_sessions s on s.id=i.session_id
          left join workbench_calls c on c.interaction_id=i.id and c.owner_actor_id=s.owner_actor_id
            and c.session_id=i.session_id and c.task_id is not distinct from i.task_id
            and c.attempt_id is not distinct from i.attempt_id and c.digest=i.subject_digest
            and c.origin='managed' and i.prompt->'subject'->>'capability_call_id'=c.id::text
            and i.prompt->'subject'->>'request_id' is null
          left join workbench_approval_log a on a.interaction_id=i.id and a.session_id=s.id
            and a.task_id is not distinct from i.task_id and a.channel_id is not null
            and a.request_id=i.prompt->'subject'->>'request_id' and a.source='user'
            and a.decision=i.response->>'decision'
         where i.id=:iid and i.status='consumed' and i.kind='tool_approval'
           and i.responded_by=:owner and s.owner_actor_id=:owner and {_owner_wait("i", self.browser_view)}
         limit 2
        """),
                    {"iid": interaction_id, "owner": owner},
                )
            )
            .mappings()
            .all()
        )
        if len(record) != 1:
            return None
        row = record[0]
        if row["call_id"] and row["kind"] in (None, "business"):
            return {
                "kind": "business",
                "call_id": str(row["call_id"]),
                "status": row["call_state"],
            }
        if row["kind"] == "codex" and not row["call_id"]:
            return {
                "kind": "codex",
                "delivery": "resolved"
                if row["resolved_at"]
                else "sent"
                if row["sent_at"]
                else "submitted",
                "outcome": row["outcome"]
                if row["outcome"] in ("completed", "failed", "declined")
                else None,
            }
        return None

    async def native_dispatch(
        self, channel_id: str, rpc_id: Any, thread: str, turn: str
    ) -> bool:
        row = await self.session.scalar(
            text("""update workbench_approval_log
            set dispatch_at=clock_timestamp() where channel_id=:channel and rpc_id=cast(:rpc as jsonb)
            and dispatch_at is null and resolved_at is null and outcome_at is null
            and summary->>'threadId'=:thread and summary->>'turnId'=:turn returning id"""),
            {"channel": channel_id, "rpc": _j(rpc_id), "thread": thread, "turn": turn},
        )
        return row is not None

    async def native_reply_receipt(
        self,
        channel_id: str,
        rpc_id: Any,
        *,
        thread: str | None = None,
        resolved: bool = False,
    ) -> dict | None:
        column = "resolved_at" if resolved else "sent_at"
        row = (
            (
                await self.session.execute(
                    text(f"""update workbench_approval_log
            set {column}=clock_timestamp()
            where channel_id=:channel and rpc_id=cast(:rpc as jsonb) and dispatch_at is not null and {column} is null
            and summary->>'threadId'=:thread
            returning id,session_id,task_id,interaction_id,decision,summary->>'turnId' as turn_id"""),
                    {"channel": channel_id, "rpc": _j(rpc_id), "thread": thread},
                )
            )
            .mappings()
            .first()
        )
        if row and row["interaction_id"] and row["decision"] == "accept":
            await self.session.execute(
                text("""update workbench_native_grants g
                set activated_at=clock_timestamp() from workbench_approval_log a
                where g.id=:interaction and a.id=:log and a.interaction_id=g.id
                and a.resolved_at is not null and a.sent_at is not null
                and g.activated_at is null and g.revoked_at is null and g.expired_at is null"""),
                {"interaction": row["interaction_id"], "log": row["id"]},
            )
        return dict(row) if row else None

    async def native_operation_result(
        self,
        channel_id: str,
        session_id: str,
        thread: str,
        turn: str,
        item: str,
        method: str,
        status: str,
    ) -> None:
        await self.session.execute(
            text("""update workbench_approval_log
            set outcome=:status, outcome_at=clock_timestamp()
            where channel_id=:channel and session_id=:sid and method=:method
            and summary->>'threadId'=:thread and summary->>'turnId'=:turn
            and summary->>'itemId'=:item and outcome_at is null"""),
            {
                "status": status,
                "channel": channel_id,
                "sid": session_id,
                "thread": thread,
                "turn": turn,
                "item": item,
                "method": method,
            },
        )

    async def log_approval(
        self,
        *,
        session_id: str,
        task_id: str | None,
        request_id: str,
        method: str,
        summary: dict,
        decision: str,
        source: str,
        interaction_id: str | None = None,
        wheel: str | None = None,
        step_id: str | None = None,
        channel_id: str | None = None,
        rpc_id: Any = None,
    ) -> None:
        await self.session.execute(
            text("""insert into workbench_approval_log (session_id, task_id, request_id, method, summary, decision, source, interaction_id, wheel, step_id, channel_id, rpc_id)
                    values (:s, :t, :r, :m, cast(:sm as jsonb), :d, :src, :i, :w, :st, :channel_id, cast(:rpc as jsonb))"""),
            {
                "s": session_id,
                "t": task_id,
                "r": request_id,
                "m": method,
                "sm": _j(summary),
                "d": decision,
                "src": source,
                "i": interaction_id,
                "w": wheel,
                "st": step_id,
                "channel_id": channel_id,
                "rpc": _j(rpc_id) if channel_id else None,
            },
        )

    # ---------- commands（网页接口 → runner） ----------

    async def list_approvals(
        self,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
        step_id: str | None = None,
    ) -> list[dict[str, Any]]:
        where, params = [], {}
        if session_id is not None:
            where.append("session_id = :s")
            params["s"] = session_id
        if task_id is not None:
            where.append("task_id = :t")
            params["t"] = task_id
        if step_id is not None:
            where.append("step_id = :st")
            params["st"] = step_id
        sql = "select id, session_id, task_id, step_id, wheel, request_id, method, summary, decision, source, interaction_id, created_at, dispatch_at, sent_at, resolved_at, outcome, outcome_at from workbench_approval_log"
        if where:
            sql += " where " + " and ".join(where)
        sql += " order by created_at, id"
        r = await self.session.execute(text(sql), params)
        return [
            {
                **dict(m),
                "id": str(m["id"]),
                "session_id": str(m["session_id"]),
                "task_id": str(m["task_id"]) if m["task_id"] else None,
                "interaction_id": str(m["interaction_id"])
                if m["interaction_id"]
                else None,
            }
            for m in r.mappings().all()
        ]

    async def require_clear_dispatch(self, session_id: str) -> None:
        if await self.session.scalar(
            text(f"""
            SELECT EXISTS (SELECT 1 FROM workbench_commands WHERE session_id=:s
            AND kind IN ('turn.start','session.start_thread','turn.interrupt') AND {_DISPATCH_HOLD})
        """),
            {"s": session_id},
        ):
            raise StaleStateVersion(
                "Verify the original command before starting another turn"
            )

    async def lock_turn_request(self, owner: str, request_id: str) -> None:
        # The first turn has no session to lock. The database key also protects
        # against another worker accepting it under a different session.
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": f"workbench.turn:{owner}:{request_id}"},
        )

    async def accepted_request(self, owner: str, request_id: str) -> dict | None:
        result = await self.session.execute(
            text(f"""
            SELECT r.*, c.status AS command_status, c.agent_target AS command_target,
                   c.payload->'agent_dispatch'->>'definition_version' AS requested_version,
                   CASE WHEN c.dispatch_state='ready' AND (
                     s.agent_target=c.agent_target AND s.sandbox_id=c.sandbox_id AND {_COMMAND_ROUTE}
                   ) IS NOT TRUE THEN 'check' ELSE c.dispatch_state END AS dispatch_state,
                   (c.status='pending' AND c.dispatch_state='ready' AND c.dispatched_at IS NULL
                    AND ({_TURN_SUPPORTED}) IS NOT TRUE) AS version_hold,
                   (c.status IN ('pending','claimed') AND c.dispatch_state='ready'
                    AND c.dispatched_at IS NULL AND NOT {_DEVICE_AVAILABLE}) AS device_hold,
                   blocker.active AS project_hold, blocker.visible_session AS blocking_session,
                   c.capability_scope,
                   st.operation_id,st.requested_turn,st.interrupt_id,si.dispatch_state AS interrupt_state,
                   ack.turn_id, ack.ack_count, ack.thread_id AS accepted_thread,
                   ack.command_id AS accepted_command, s.thread_id AS current_thread,
                   EXISTS(SELECT 1 FROM workbench_session_events e
                       WHERE e.session_id=r.session_id AND e.event_type='turn/completed'
                        AND e.cursor>r.cursor AND ack.ack_count=1
                        AND {_same_turn("e", "ack.thread_id", "ack.turn_id")}) AS finished
            FROM workbench_turn_requests r
            JOIN workbench_sessions s ON s.id=r.session_id AND s.owner_actor_id=r.owner_actor_id
            LEFT JOIN workbench_commands c ON c.id=r.command_id AND c.session_id=r.session_id
            LEFT JOIN LATERAL (
                SELECT true AS active,
                    CASE WHEN a.owner_actor_id=r.owner_actor_id AND NOT {_test_task("a")}
                        AND EXISTS (SELECT 1 FROM workbench_sessions holder
                             WHERE holder.id=a.session_id AND holder.owner_actor_id=r.owner_actor_id
                               AND holder.project_id=s.project_id AND holder.archived_at IS NULL
                               AND NOT {_test_session("holder")})
                        THEN a.session_id END AS visible_session
                {_PROJECT_HOLDER}
                  AND c.dispatch_state='ready' AND c.dispatched_at IS NULL
                  AND c.status IN ('pending','claimed')
                ORDER BY a.created_at,a.id LIMIT 1
            ) blocker ON TRUE
            LEFT JOIN workbench_turn_stops st ON st.owner_actor_id=r.owner_actor_id AND st.request_id=r.request_id
            LEFT JOIN workbench_commands si ON si.id=st.interrupt_id
            LEFT JOIN LATERAL (
                SELECT count(*) AS ack_count, min({_event_thread("e")}) AS thread_id,
                    min(e.payload->>'command_id') AS command_id,
                    min(nullif(e.payload#>>'{{turn,id}}','')) FILTER (
                      WHERE e.cursor>r.cursor AND e.payload->>'request_id'=r.request_id
                       AND {_same_turn("e", _event_thread("e"), "e.payload->'turn'->>'id'")} AND
                       (NOT (e.payload ? 'command_id') OR e.payload->>'command_id'=r.command_id::text)
                    ) AS turn_id
                FROM workbench_session_events e
                WHERE e.session_id=r.session_id AND e.event_type='turn/accepted'
                  AND (e.payload->>'request_id'=r.request_id OR e.payload->>'command_id'=r.command_id::text)
                  AND coalesce(e.payload->>'by','user')='user'
            ) ack ON TRUE
            WHERE r.owner_actor_id=:owner AND r.request_id=:request
        """),
            {
                "owner": owner,
                "request": request_id,
                **_route_parameters(),
            },
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def record_turn_stop(
        self, owner: str, request_id: str, operation: str, turn_id: str | None
    ) -> None:
        recorded = await self.session.scalar(
            text("""
            INSERT INTO workbench_turn_stops(owner_actor_id,request_id,operation_id,requested_turn)
            VALUES (:owner,:request,:op,:turn)
            ON CONFLICT DO NOTHING RETURNING operation_id
        """),
            {"owner": owner, "request": request_id, "op": operation, "turn": turn_id},
        )
        if not recorded:
            raise StaleStateVersion("Stop operation was already bound")

    async def bind_interrupt(self, owner: str, request_id: str, command: str) -> None:
        bound = await self.session.scalar(
            text("""
            UPDATE workbench_turn_stops SET interrupt_id=:command
            WHERE owner_actor_id=:owner AND request_id=:request AND interrupt_id IS NULL RETURNING operation_id
        """),
            {"owner": owner, "request": request_id, "command": command},
        )
        if not bound:
            raise StaleStateVersion("Stop already dispatched")

    async def withdraw_prepared_start(self, cmd: dict) -> None:
        # Only the original dispatcher, immediately before calling turn/start.
        await self.require_dispatch(cmd)
        changed = await self.session.scalar(
            text("""
             UPDATE workbench_commands SET status='done',dispatch_state='cancelled',finished_at=clock_timestamp()
             WHERE id=:id AND kind='turn.start' AND dispatch_state='sent' AND EXISTS (
                SELECT 1 FROM workbench_turn_requests r JOIN workbench_turn_stops st USING(owner_actor_id,request_id)
                WHERE r.command_id=:id AND st.interrupt_id IS NULL
             ) RETURNING id
        """),
            {"id": cmd["id"]},
        )
        if not changed:
            raise StaleStateVersion("No matching stop request")

    async def task_interrupt_state(
        self, session_id: str, task_id: str, command: str
    ) -> str:
        # An interrupt acknowledgement only proves the request reached the host.
        # Require the original thread and turn's completion to report an ended turn.
        state = await self.session.scalar(
            text(f"""
            SELECT CASE
              WHEN EXISTS (SELECT FROM workbench_session_events e
                WHERE e.session_id=c.session_id AND e.event_type='turn/completed'
                  AND {_same_turn("e", "c.payload->>'thread_id'", "c.payload->>'turn_id'")})
                THEN 'ended'
              WHEN c.dispatch_state='ready' AND c.status IN ('pending','claimed') THEN 'queued'
              WHEN EXISTS (SELECT FROM workbench_session_events e
                WHERE e.session_id=c.session_id AND e.event_type='turn/stop_requested'
                  AND e.payload->>'command_id'=c.id::text AND e.payload @> c.payload)
                THEN 'requested'
              ELSE 'check' END
            FROM workbench_commands c
            WHERE c.id=:cmd AND c.session_id=:sid AND c.kind='turn.interrupt'
              AND c.payload->>'task_id'=:task
        """),
            {"cmd": command, "sid": session_id, "task": task_id},
        )
        return state or "check"

    async def change_task_control(
        self, task_id: str, *, revision: int, paused: bool
    ) -> None:
        # A pause must not invalidate an outstanding clarification by advancing
        # task.state_version. Its own version is checked at claim and send.
        current = await self.session.scalar(
            text("""
           UPDATE workbench_tasks SET control_revision=control_revision+1,
             paused_at=CASE WHEN :pause THEN clock_timestamp() END
           WHERE id=:tid AND control_revision=:rev RETURNING control_revision
        """),
            {"tid": task_id, "rev": revision, "pause": paused},
        )
        if current is None:
            raise StaleStateVersion("The commission control changed")

    async def cancel_task_commands(
        self, session_id: str, task_id: str
    ) -> list[str | None]:
        # Workers holding a ready command must still pass require_dispatch.
        rows = await self.session.execute(
            text("""
            UPDATE workbench_commands c
            SET status='done',dispatch_state='cancelled',finished_at=clock_timestamp()
            WHERE c.session_id=:sid AND c.status IN ('pending','claimed')
              AND c.dispatch_state='ready' AND c.dispatched_at IS NULL
              AND ((c.kind IN ('task.drive','task.reconnect') AND c.payload->>'task_id'=:task)
                OR (c.kind='approval.respond' AND EXISTS (
                    SELECT 1 FROM workbench_interactions i
                    WHERE i.session_id=c.session_id AND i.task_id::text=:task
                      AND i.id::text=c.payload->>'interaction_id')))
            RETURNING CASE WHEN c.kind='approval.respond' THEN c.payload->>'interaction_id' END
        """),
            {"sid": session_id, "task": task_id},
        )
        return list(rows.scalars())

    async def cancel_before_dispatch(
        self, session_id: str, command: str, request_id: str
    ) -> bool:
        return bool(
            await self.session.scalar(
                text("""
            UPDATE workbench_commands SET status='done',dispatch_state='cancelled',finished_at=clock_timestamp()
            WHERE id=:command AND session_id=:session AND kind='turn.start'
              AND payload->>'request_id'=:request AND status IN ('pending','claimed') AND dispatch_state='ready'
              AND dispatched_at IS NULL RETURNING id
        """),
                {"command": command, "session": session_id, "request": request_id},
            )
        )

    async def record_turn_request(self, record: dict) -> None:
        await self.session.execute(
            text("""
            INSERT INTO workbench_turn_requests
             (owner_actor_id,request_id,request_digest,entry,session_id,session_revision,kind,project_id,cursor,command_id)
            VALUES (:owner,:request_id,:request_digest,:entry,:session_id,:session_revision,:kind,:project_id,:cursor,:command_id)
        """),
            record,
        )

    async def enqueue_command(
        self, *, session_id: str, sandbox_id: str, kind: str, payload: dict
    ) -> str:
        cid = str(uuid.uuid4())
        # Read the target from the trusted session, never from caller-supplied arguments.
        routing = await self.session.execute(
            text("""SELECT s.agent_target, s.owner_actor_id FROM workbench_sessions s
                    JOIN workbench_sandboxes b ON b.id=s.sandbox_id AND b.owner_actor_id=s.owner_actor_id
                    WHERE s.id=:session AND b.id=:sandbox"""),
            {"session": session_id, "sandbox": sandbox_id},
        )
        row = routing.first()
        if row is None or not row[0]:
            raise StaleStateVersion("Command has no matching session and sandbox")
        target, owner = row
        collaboration_runtime.reject_identity(payload)
        if kind in ("task.drive", "task.reconnect", "approval.respond"):
            control = await self.session.execute(
                text("""
                SELECT t.id,t.control_revision FROM workbench_tasks t
                WHERE t.session_id=:s AND t.owner_actor_id=:o AND
                  ((:reply AND EXISTS(SELECT FROM workbench_interactions i WHERE i.task_id=t.id
                    AND i.session_id=t.session_id AND i.id::text=:iid))
                  OR (NOT :reply AND t.id::text=:tid))
                FOR UPDATE OF t
            """),
                {
                    "s": session_id,
                    "o": owner,
                    "reply": kind == "approval.respond",
                    "iid": str(payload.get("interaction_id")),
                    "tid": str(payload.get("task_id")),
                },
            )
            existing = control.first()
            if not existing and (kind != "approval.respond" or "task_id" in payload):
                raise StaleStateVersion(
                    "Command requires its original session and task"
                )
            if existing:
                payload = {
                    **payload,
                    "task_id": str(existing.id),
                    "control_revision": existing.control_revision,
                }
        payload = collaboration_runtime.runtime.prepare_command(target, kind, payload)
        await self.session.execute(
            text(
                """insert into workbench_commands (id, session_id, sandbox_id, kind, payload, agent_target)
                   values (:id, :s, :sb, :k, cast(:p as jsonb), :target)"""
            ),
            {
                "id": cid,
                "s": session_id,
                "sb": sandbox_id,
                "k": kind,
                "p": _j(payload),
                "target": target,
            },
        )
        return cid

    # ---------- sandbox leases（runner 分片，F-LEDGER-02） ----------
    async def record_runner_poll(
        self,
        instance: uuid.UUID,
        *,
        definition: str | None,
        version: str | None,
        successful: bool,
        connections: int,
        valid_seconds: int,
    ) -> None:
        await self.session.execute(
            text("""
            INSERT INTO workbench_runner_observations
                (instance, definition, version, observed_at, valid_until, successful, connections)
            VALUES (:instance, :definition, :version, statement_timestamp(),
                statement_timestamp()+make_interval(secs => :ttl), :ok, :connections)
            ON CONFLICT (instance) DO UPDATE SET
                definition=excluded.definition, version=excluded.version,
                observed_at=excluded.observed_at, valid_until=excluded.valid_until,
                successful=excluded.successful, connections=excluded.connections
        """),
            dict(
                instance=instance,
                definition=definition,
                version=version,
                ttl=valid_seconds,
                ok=successful,
                connections=connections,
            ),
        )
        await self.session.execute(
            text("""
            DELETE FROM workbench_runner_observations
            WHERE valid_until < statement_timestamp() - interval '1 day'
        """)
        )

    async def forget_runner(self, instance: uuid.UUID) -> None:
        await self.session.execute(
            text("""
            DELETE FROM workbench_runner_observations WHERE instance=:instance
        """),
            dict(instance=instance),
        )

    async def platform_activity(
        self, definition: str | None, version: str | None
    ) -> dict[str, Any]:
        # No lease acquisition, retry or reconciliation on the diagnostic path.
        result = await self.session.execute(
            text(f"""
            WITH pulses AS (
                SELECT observed_at, connections, successful,
                       valid_until > statement_timestamp() AS recent,
                       (definition=:definition AND version=:version) IS TRUE AS matches
                FROM workbench_runner_observations
            ), service AS (
                SELECT max(observed_at) AS last_report,
                       count(*) FILTER (WHERE recent AND matches AND successful) AS polling,
                       count(*) FILTER (WHERE recent AND matches AND NOT successful) AS failing,
                       count(*) FILTER (WHERE recent AND NOT matches) AS other_versions,
                       count(*) FILTER (WHERE NOT recent) AS stale,
                       sum(connections) FILTER (WHERE recent AND matches AND successful) AS connections
                FROM pulses
            ), commands AS (
                SELECT count(*) FILTER (WHERE status='pending' AND dispatch_state='ready') AS waiting,
                       count(*) FILTER (WHERE status='claimed' AND dispatch_state IN ('ready','sent')) AS claimed,
                       count(*) FILTER (WHERE {_DISPATCH_HOLD}) AS needs_check,
                       min(created_at) FILTER (WHERE status='pending' AND dispatch_state='ready') AS first_wait
                FROM workbench_commands
                WHERE status IN ('pending','claimed') OR {_DISPATCH_HOLD}
            )
            SELECT statement_timestamp() AS checked_at, service.*, waiting, claimed, needs_check,
                greatest(0, floor(extract(epoch FROM statement_timestamp()-first_wait)))::bigint AS oldest_seconds,
                (SELECT count(*) FROM workbench_sandbox_leases
                 WHERE expires_at > statement_timestamp()) AS live_leases
            FROM service CROSS JOIN commands
        """),
            dict(definition=definition, version=version),
        )
        return dict(result.mappings().one())

    async def acquire_leases(self, *, runner_id: str, ttl_seconds: int) -> list[str]:
        """给有待办命令、或有委托要人推（排队、在跑、等审批）的沙箱拿租约：没有租约、租约已过期、或本来就是这个名字的才拿得到；返回拿到的沙箱 id。哪些是本进程新拿到的，由 runner 自己记（0034）。"""
        r = await self.session.execute(
            text(
                f"""with wanted as (
                     select c.sandbox_id from workbench_commands c join workbench_sessions s
                       on s.id=c.session_id and s.sandbox_id=c.sandbox_id and s.agent_target=c.agent_target
                     where c.status = 'pending' and c.dispatch_state='ready' and c.agent_target=any(:targets)
                       and {_DISPATCHABLE}
                     union
                     -- A saved continuation can outlive the process that held the original lease.
                     select s.sandbox_id from workbench_operation_needs n
                     join workbench_sessions s on s.id=n.session_id and s.owner_actor_id=n.owner_actor_id
                     where n.state='waiting' and s.agent_target=any(:targets) and {_SESSION_ROUTE}
                     union
                     select h.sandbox_id {_LOOKUP_SOURCE}
                     where {_LOOKUP_DUE}
                       and not exists (
                         select 1 from workbench_interactions i join workbench_sessions x on x.id=i.session_id
                         where x.sandbox_id=h.sandbox_id and i.status='pending' and i.kind in ('tool_approval','question'))
                     union
                     -- 有委托要人推的沙箱：上一任 runner 死了或同名重启了，没有待办命令也要拿下来对账（0034）
                     select s.sandbox_id from workbench_tasks t join workbench_sessions s on s.id = t.session_id
                     where s.agent_target=any(:targets) and t.owner_actor_id=s.owner_actor_id
                       and {_SESSION_ROUTE} and t.state in ('RECEIVED', 'VALIDATING', 'QUEUED', 'RUNNING', 'WAITING')
                     union
                     select s.sandbox_id from workbench_attempts a
                     join workbench_tasks t on t.id=a.task_id
                     join workbench_sessions s on s.id=t.session_id
                     where s.agent_target=any(:targets) and {INSTRUCTION_CLEANUP}
                       and coalesce((a.refs->'instruction_unit'->>'retry_after')::bigint, 0) <= extract(epoch from now())
                   ), available as materialized (
                     select host.id as sandbox_id from workbench_sandboxes host
                     join wanted on wanted.sandbox_id=host.id
                     where {_READY_HOST} order by host.id for share of host skip locked
                   ), taken as (
                     insert into workbench_sandbox_leases (sandbox_id, runner_id, expires_at, acquired_at, updated_at)
                     select sandbox_id, :r, now() + make_interval(secs => :ttl), now(), now() from available
                     on conflict (sandbox_id) do update
                       set runner_id = excluded.runner_id, expires_at = excluded.expires_at,
                           generation = CASE WHEN workbench_sandbox_leases.expires_at>clock_timestamp()
                               THEN workbench_sandbox_leases.generation ELSE gen_random_uuid() END,
                           acquired_at = CASE WHEN workbench_sandbox_leases.expires_at>clock_timestamp()
                               THEN workbench_sandbox_leases.acquired_at ELSE clock_timestamp() END,
                           updated_at = clock_timestamp()
                       where workbench_sandbox_leases.runner_id = excluded.runner_id
                          or workbench_sandbox_leases.expires_at <= clock_timestamp()
                     returning sandbox_id
                   )
                   select sandbox_id from taken"""
            ),
            {
                "r": runner_id,
                "ttl": ttl_seconds,
                **_lookup_parameters(),
            },
        )
        return [str(x[0]) for x in r.all()]

    async def sandbox_generation(
        self, sandbox_id: str, *, runner_id: str, lock: bool = False
    ) -> str | None:
        # Check the deadline after any row lock wait, not just when the scan
        # starts. Hold the lock for local session changes only, never over I/O.
        return await self.session.scalar(
            text(f"""
                WITH candidate AS MATERIALIZED (
                    SELECT generation, expires_at FROM workbench_sandbox_leases
                    WHERE sandbox_id=:sandbox AND runner_id=:runner
                    AND EXISTS (SELECT 1 FROM workbench_sandboxes host WHERE host.id=:sandbox AND {_READY_HOST})
                    {"FOR SHARE" if lock else ""}
                )
                SELECT generation::text FROM candidate WHERE expires_at>clock_timestamp()
            """),
            {"sandbox": sandbox_id, "runner": runner_id},
        )

    async def sandbox_held(self, sandbox_id: str) -> bool:
        r = await self.session.execute(
            text(
                """select 1 from workbench_sandbox_leases
                   where sandbox_id = :s and expires_at > clock_timestamp()"""
            ),
            {"s": sandbox_id},
        )
        return r.first() is not None

    async def renew_leases(
        self, *, runner_id: str, ttl_seconds: int, generations: list[str] | None = None
    ) -> list[str]:
        r = await self.session.execute(
            text(
                f"""WITH held AS MATERIALIZED (
                    SELECT sandbox_id,generation,expires_at FROM workbench_sandbox_leases lease
                    WHERE runner_id=:r AND expires_at>clock_timestamp()
                    AND EXISTS (SELECT 1 FROM workbench_sandboxes host WHERE host.id=lease.sandbox_id AND {_READY_HOST})
                    AND (cast(:generations as uuid[]) IS NULL OR generation=ANY(cast(:generations as uuid[])))
                    ORDER BY sandbox_id FOR UPDATE
                )
                UPDATE workbench_sandbox_leases l
                SET expires_at=clock_timestamp()+make_interval(secs => :ttl), updated_at=clock_timestamp()
                FROM held h WHERE h.sandbox_id=l.sandbox_id AND h.generation=l.generation
                AND h.expires_at>clock_timestamp() RETURNING l.sandbox_id"""
            ),
            {"r": runner_id, "ttl": ttl_seconds, "generations": generations},
        )
        return [str(x[0]) for x in r.all()]

    async def release_leases(self, *, runner_id: str) -> None:
        # 到期而不是删除：运行身份对这张表只有 SELECT/INSERT/UPDATE（数据库策略不发 DELETE）
        await self.session.execute(
            text(
                "update workbench_sandbox_leases set expires_at = now(), updated_at = now() where runner_id = :r"
            ),
            {"r": runner_id},
        )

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

    async def claim_commands(
        self, *, claimed_by: str, limit: int = COMMAND_BATCH
    ) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                f"""update workbench_commands set status = 'claimed', claimed_by = :by, claimed_at = clock_timestamp(),
                       lease_generation=live.generation
                   FROM workbench_sandbox_leases live
                   WHERE live.sandbox_id=workbench_commands.sandbox_id AND live.runner_id=:by
                   AND live.expires_at>clock_timestamp() AND workbench_commands.id in (
                     select c.id from workbench_commands c
                     join workbench_sandbox_leases l on l.sandbox_id = c.sandbox_id
                     join workbench_sessions s on s.id=c.session_id and s.sandbox_id=c.sandbox_id
                          and s.agent_target=c.agent_target
                     where c.status = 'pending' and c.dispatch_state='ready' and l.runner_id = :by and l.expires_at > clock_timestamp()
                       and c.agent_target=any(:targets) and {_DISPATCHABLE}
                     order by c.created_at limit :l for update of c skip locked
                   ) returning workbench_commands.*"""
            ),
            {
                "by": claimed_by,
                "l": limit,
                **_route_parameters(),
                "targets": list(collaboration_runtime.runtime.targets),
            },
        )
        out = []
        for m in r.mappings().all():
            d = dict(m)
            for k in ("id", "session_id", "sandbox_id"):
                d[k] = str(d[k])
            out.append(d)
        return out

    async def _lock_claimed_command(self, command_id: str) -> None:
        # An UPDATE can evaluate the lease predicate before waiting for its
        # target row. Get that lock first so the next statement sees the
        # current lease, including any takeover committed during the wait.
        await self.session.execute(
            text("""SELECT id FROM workbench_commands
                WHERE id=:id AND status='claimed' FOR NO KEY UPDATE"""),
            {"id": command_id},
        )

    async def require_dispatch(
        self, cmd: dict, *, begin: bool = False, scope: str | None = None
    ) -> None:
        # Lock only over a short local transaction. The network call happens after commit.
        await self._lock_claimed_command(cmd["id"])
        row = await self.session.scalar(
            text(f"""
                UPDATE workbench_commands c
                SET dispatch_state='sent', dispatched_at=coalesce(c.dispatched_at,clock_timestamp()),
                    capability_scope=coalesce(:scope,c.capability_scope)
                FROM workbench_sandbox_leases l,workbench_sessions s
                WHERE c.id=:id AND c.status='claimed' AND c.dispatch_state=:phase
                AND c.session_id=:session_id AND c.kind=:kind AND c.payload=CAST(:body AS jsonb)
                AND c.agent_target=:agent_target AND c.sandbox_id=:sandbox_id
                AND c.claimed_by=:claimed_by AND c.claimed_at=:claimed_at
                AND c.lease_generation=:lease_generation AND c.lease_generation=l.generation
                AND l.runner_id=c.claimed_by AND l.sandbox_id=c.sandbox_id AND l.expires_at>clock_timestamp()
                AND s.id=c.session_id AND s.agent_target=c.agent_target AND s.sandbox_id=c.sandbox_id
                AND {_DISPATCHABLE}
                RETURNING c.id
            """),
            {
                **cmd,
                "body": _j(cmd["payload"]),
                **_route_parameters(),
                "scope": scope,
                "phase": "ready" if begin else "sent",
            },
        )
        if row is None:
            raise StaleStateVersion("Command claim expired or target changed")

    async def bind_native_turn(self, cmd: dict, binding: dict) -> None:
        # require_dispatch already checked and locked this exact claim.
        bound = await self.session.scalar(
            text("""
            UPDATE workbench_turn_claims SET native_binding=CAST(:binding AS jsonb)
            WHERE command_id=:id AND session_id=:session_id AND generation=:lease_generation
                AND claimed_at=:claimed_at AND dispatch_started_at IS NOT NULL
                AND closed_at IS NULL AND native_binding IS NULL
            RETURNING ordinal
        """),
            {**cmd, "binding": _j(binding)},
        )
        if not bound:
            raise StaleStateVersion("Original turn claim changed")

    async def take_turn_lookup(self, runner_id: str) -> dict | None:
        row = (
            (
                await self.session.execute(
                    text(f"""
            WITH due AS (
                SELECT h.command_id,h.ordinal,l.generation AS reader_generation
                {_LOOKUP_SOURCE}
                JOIN workbench_sandbox_leases l ON l.sandbox_id=h.sandbox_id
                WHERE {_LOOKUP_DUE} AND l.runner_id=:reader AND l.expires_at>clock_timestamp()
                ORDER BY h.closed_at,h.command_id LIMIT 1 FOR UPDATE OF h SKIP LOCKED
            )
            UPDATE workbench_turn_claims h
            SET lookup_attempts=h.lookup_attempts+1, lookup_generation=d.reader_generation,
                lookup_after=clock_timestamp()+CASE WHEN h.lookup_attempts=0 THEN interval '15 seconds'
                                                      ELSE interval '60 seconds' END
            FROM due d, workbench_commands c
            WHERE h.command_id=d.command_id AND h.ordinal=d.ordinal AND c.id=h.command_id
            RETURNING h.command_id,h.ordinal,h.session_id,h.sandbox_id,h.owner_actor_id,
                      h.request_id,h.native_binding,h.lookup_attempts,h.lookup_generation,c.payload
        """),
                    {**_lookup_parameters(), "reader": runner_id},
                )
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None

    async def verify_turn_lookup(
        self, ticket: dict, runner_id: str, turn_id: str
    ) -> int | None:
        # Caller holds Session, then sandbox. Reject a stale reader even if the
        # new process reuses its runner name or the old reply finally arrived.
        return await self.session.scalar(
            text(f"""
            SELECT r.cursor
            {_LOOKUP_SOURCE}
            JOIN workbench_sandbox_leases l ON l.sandbox_id=h.sandbox_id
            WHERE h.command_id=:command_id AND h.ordinal=:ordinal
                AND h.lookup_generation=:lookup_generation AND h.lookup_attempts=:lookup_attempts
                AND h.lookup_generation=l.generation AND h.lookup_after>clock_timestamp()
                AND h.native_binding=CAST(:binding AS jsonb) AND c.payload=CAST(:payload AS jsonb)
                AND l.runner_id=:reader AND l.expires_at>clock_timestamp()
                AND {_LOOKUP_BOUND}
                AND NOT EXISTS (SELECT 1 FROM workbench_session_events e WHERE e.session_id=h.session_id
                    AND e.event_type='turn/accepted' AND ((e.payload#>>'{{turn,id}}'=:turn_id
                        AND {_possibly_same_thread("e", "s.thread_id")})
                        OR e.payload->>'request_id'=h.request_id OR e.payload->>'command_id'=c.id::text))
                AND NOT EXISTS (SELECT 1 FROM workbench_attempts a WHERE a.session_id=h.session_id
                    AND (a.thread_id IS NULL OR a.thread_id=s.thread_id)
                    AND (a.refs->>'runtime_turn_id'=:turn_id OR a.turn_ids ? :turn_id))
            FOR UPDATE OF c,h,l
        """),
            {
                **_lookup_parameters(),
                **ticket,
                "reader": runner_id,
                "turn_id": turn_id,
                "payload": _j(ticket["payload"]),
                "binding": _j(ticket["native_binding"]),
            },
        )

    async def finish_turn_lookup(self, ticket: dict, runner_id: str) -> None:
        found = await self.session.scalar(
            text("""
            WITH matched AS (
              UPDATE workbench_turn_claims h SET recovered_at=clock_timestamp()
              FROM workbench_sandbox_leases l
              WHERE h.command_id=:command_id AND h.ordinal=:ordinal
               AND l.sandbox_id=h.sandbox_id AND l.generation=h.lookup_generation
               AND l.runner_id=:reader AND l.expires_at>clock_timestamp()
               AND h.lookup_generation=:lookup_generation AND h.lookup_attempts=:lookup_attempts
               AND h.lookup_after>clock_timestamp() AND h.recovered_at IS NULL AND h.outcome='check'
              RETURNING h.command_id
            )
            UPDATE workbench_commands c SET status='done',dispatch_state='confirmed',error=NULL
            FROM matched WHERE c.id=matched.command_id AND c.status='failed' AND c.dispatch_state='check'
            RETURNING c.id
        """),
            {**ticket, "reader": runner_id},
        )
        if not found:
            raise StaleStateVersion("Turn lookup no longer held")

    async def defer_unsent_claim(self, cmd: dict) -> None:
        # This worker observed a local refusal before marking dispatch. Never
        # free a sent operation, a different claim or a newer lease generation.
        await self.session.execute(
            text("""
            UPDATE workbench_commands c SET status='pending', claimed_at=NULL,
                claimed_by=NULL,lease_generation=NULL
            FROM workbench_sandbox_leases l
            WHERE c.id=:id AND c.kind=:kind AND c.kind IN ('turn.start','session.start_thread')
              AND c.session_id=:session_id AND c.sandbox_id=:sandbox_id AND c.agent_target=:agent_target
              AND c.payload=CAST(:body AS jsonb) AND c.status='claimed'
              AND c.dispatch_state='ready' AND c.dispatched_at IS NULL
              AND c.claimed_by=:claimed_by AND c.claimed_at=:claimed_at
              AND c.lease_generation=:lease_generation AND l.sandbox_id=c.sandbox_id
              AND l.runner_id=c.claimed_by AND l.generation=c.lease_generation
              AND l.expires_at>clock_timestamp()
        """),
            {**cmd, "body": _j(cmd["payload"])},
        )

    async def finish_command(
        self,
        command_id: str,
        *,
        claimed_by: str,
        claimed_at: datetime,
        lease_generation: str,
        error: str | None = None,
        start_withheld: bool = False,
    ) -> bool:
        await self._lock_claimed_command(command_id)
        row = await self.session.scalar(
            text("""UPDATE workbench_commands c
                SET status=:st,finished_at=clock_timestamp(),error=:e,dispatch_state=:phase
                FROM workbench_sandbox_leases l, workbench_sessions s
                WHERE c.id=:id AND c.status='claimed' AND c.dispatch_state='sent'
                AND c.claimed_by=:by AND c.claimed_at=:at AND c.lease_generation=:generation
                AND c.sandbox_id=l.sandbox_id AND c.lease_generation=l.generation
                AND l.runner_id=c.claimed_by AND l.expires_at>clock_timestamp()
                AND s.id=c.session_id AND s.agent_target=c.agent_target AND s.sandbox_id=c.sandbox_id
                AND (NOT :withheld OR (c.kind='turn.start' AND NOT EXISTS (
                   SELECT FROM workbench_session_events e
                    WHERE e.session_id=c.session_id AND e.event_type='turn/accepted'
                      AND (e.payload->>'command_id'=c.id::text OR e.payload->>'request_id'=c.payload->>'request_id')
                ) AND NOT EXISTS (
                   SELECT FROM workbench_turn_claims h WHERE h.command_id=c.id AND h.native_binding IS NOT NULL
                )))
                RETURNING c.id"""),
            {
                "st": "failed" if error else "done",
                "phase": "cancelled"
                if start_withheld
                else "check"
                if error
                else "confirmed",
                "withheld": start_withheld,
                "e": error,
                "id": command_id,
                "by": claimed_by,
                "at": claimed_at,
                "generation": lease_generation,
            },
        )
        return row is not None

    async def requeue_stale_commands(self) -> int:
        # Host ACKs survive a crash before finish_command. Never synthesize a receipt.
        rows = await self.session.execute(
            text("""
            WITH lost AS (
                SELECT c.id,c.dispatch_state,
                    c.kind='turn.start' AND 1=(
                        SELECT count(*) FROM workbench_session_events e
                        WHERE e.session_id=c.session_id AND e.event_type='turn/accepted'
                        AND e.payload->>'command_id'=c.id::text
                        AND e.payload->>'request_id'=c.payload->>'request_id'
                        AND nullif(e.payload#>>'{turn,id}','') IS NOT NULL
                    ) AS acknowledged
                FROM workbench_commands c
                WHERE c.status='claimed' AND c.dispatch_state IN ('ready','sent')
                AND c.agent_target=ANY(:targets) AND NOT EXISTS (
                    SELECT 1 FROM workbench_sandbox_leases l WHERE l.sandbox_id=c.sandbox_id
                    AND l.generation=c.lease_generation AND l.runner_id=c.claimed_by
                    AND l.expires_at>clock_timestamp()
                ) FOR UPDATE OF c SKIP LOCKED
            )
            UPDATE workbench_commands c
            SET status=CASE WHEN x.acknowledged THEN 'done' WHEN x.dispatch_state='ready' THEN 'pending' ELSE 'failed' END,
                dispatch_state=CASE WHEN x.acknowledged THEN 'confirmed' WHEN x.dispatch_state='ready' THEN 'ready' ELSE 'check' END,
                finished_at=CASE WHEN x.acknowledged OR x.dispatch_state='sent' THEN clock_timestamp() END,
                error=CASE WHEN NOT x.acknowledged AND x.dispatch_state='sent' THEN 'dispatch_verification_required' END,
                claimed_by=CASE WHEN x.acknowledged OR x.dispatch_state='sent' THEN c.claimed_by END,
                claimed_at=CASE WHEN x.acknowledged OR x.dispatch_state='sent' THEN c.claimed_at END,
                lease_generation=CASE WHEN x.acknowledged OR x.dispatch_state='sent' THEN c.lease_generation END
            FROM lost x WHERE c.id=x.id RETURNING c.status,c.session_id,c.id,c.kind,c.payload->>'request_id'
        """),
            {"targets": list(collaboration_runtime.runtime.targets)},
        )
        count = 0
        for state, sid, cid, kind, request in rows:
            if state == "pending":
                count += 1
            elif state == "failed":
                await self.append_event(
                    session_id=str(sid),
                    kind="error",
                    event_type="command/verification_required",
                    payload={
                        "command_id": str(cid),
                        "kind": kind,
                        "request_id": request,
                    },
                )
        return count

    async def get_session_by_thread(
        self, thread_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                f"""SELECT s.* FROM workbench_sessions s
                     WHERE s.thread_id=:t AND s.agent_target=ANY(:targets)
                       AND {_SESSION_ROUTE}"""
                # Match get_session: do not block a concurrent event's FK check
                # while waiting for its cursor advisory lock.
                + (" FOR NO KEY UPDATE OF s" if for_update else "")
            ),
            {"t": thread_id, "targets": list(collaboration_runtime.runtime.targets)},
        )
        row = r.mappings().one_or_none()
        return _session_view(row) if row else None

    async def attempt_for_runtime_turn(
        self, *, session_id: str, thread_id: str, turn_id: str
    ) -> dict[str, Any] | None:
        result = await self.session.execute(
            text("""select a.* from workbench_attempts a
                    join workbench_tasks t on t.id = a.task_id
                    join workbench_sessions s on s.id=t.session_id
                    where t.session_id = :session and s.thread_id=:thread
                      and a.thread_id=:thread
                      and (t.thread_id is null or t.thread_id=:thread)
                      and a.refs->>'runtime_turn_id' = :turn"""),
            {"session": session_id, "thread": thread_id, "turn": turn_id},
        )
        rows = result.mappings().all()
        # Ambiguous identity is not authority, even if a corrupted row matches.
        return dict(rows[0]) if len(rows) == 1 else None

    async def is_accepted_user_turn(
        self, *, session_id: str, thread_id: str, turn_id: str
    ) -> bool:
        result = await self.session.execute(
            text(f"""select exists(select 1 from workbench_session_events e
                    join workbench_sessions s on s.id=e.session_id
                    where e.session_id=:session and s.thread_id=:thread
                      and e.event_type='turn/accepted' and e.payload->>'by'='user'
                      and {_same_turn("e", "s.thread_id", ":turn")})"""),
            {"session": session_id, "thread": thread_id, "turn": turn_id},
        )
        return bool(result.scalar())

    async def observed_mcp_call(
        self, *, session_id: str, thread_id: str, turn_id: str, call_id: str
    ) -> dict[str, Any] | None:
        result = await self.session.execute(
            # A legacy completion without a thread cannot prove the call is still live.
            text(f"""select e.payload from workbench_session_events e
                    join workbench_sessions s on s.id=e.session_id
                    where e.session_id=:session and s.thread_id=:thread
                      and e.event_type = 'item/started'
                      and {_same_turn("e", "s.thread_id", ":turn")}
                      and e.payload->'item'->>'id' = :call
                      and e.payload->'item'->>'type' = 'mcpToolCall'
                      and not exists(select 1 from workbench_session_events done
                        where done.session_id = e.session_id
                          and done.event_type = 'turn/completed'
                          and :turn in (done.payload->>'turnId', done.payload->'turn'->>'id')
                          and {_possibly_same_thread("done", "s.thread_id")})
                    order by e.cursor desc limit 1"""),
            {
                "session": session_id,
                "thread": thread_id,
                "turn": turn_id,
                "call": call_id,
            },
        )
        row = result.scalar()
        return dict(row) if row else None

    async def get_interaction_by_request(
        self, *, session_id: str, request_id: str
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                """select * from workbench_interactions where session_id = :s and kind = 'tool_approval'
                   and prompt->'subject'->>'request_id' = :r order by created_at desc limit 1"""
            ),
            {"s": session_id, "r": request_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None


class SqlWorkbenchStores:
    """端口 `WorkbenchStores` 的实现：每个工作单元一个数据库会话、一个仓储。"""

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], *, operations=()
    ):
        self._sessions = session_factory
        self._operations = operations

    @asynccontextmanager
    async def __call__(self):
        async with self._sessions() as session:
            yield WorkbenchRepository(session, operations=self._operations)
