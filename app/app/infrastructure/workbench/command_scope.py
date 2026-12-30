from __future__ import annotations

from app.application.workbench import collaboration_runtime
from app.domain.workbench.ai_roles import INTERACTOR
from app.domain.workbench.engine_release import CODEX_VERSION, LINK_VERSION
from app.domain.workbench.projects import (
    HANDS_ON,
)
from app.domain.workbench.scheduling import LOOKUP_PROFILE
from app.domain.workbench.states import TURN_HOLD_SECONDS
from app.infrastructure.workbench.transaction_support import _j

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
                AND original.payload->'resources' IS NOT DISTINCT FROM c.payload->'resources'
                AND ((c.payload ? 'resources') <> (c.payload ? 'operation_need'))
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


def _device_parameters() -> dict:
    return {
        "hands_on": list(HANDS_ON),
        "native_version": CODEX_VERSION,
        "link_version": LINK_VERSION,
    }


def _route_parameters() -> dict:
    return {
        "target_fields": list(collaboration_runtime.TARGET_FIELDS),
        **_device_parameters(),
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
          AND device.agent_version=:link_version AND device.codex_version=:native_version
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
    }
