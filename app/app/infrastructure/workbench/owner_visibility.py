"""SQL projections shared by owner-facing workbench reads and linked receipts.

Aliases and origin literals are internal constants. Values from requests are bound
by the calling query.
"""

from typing import Any

from app.domain.workbench.bounded_turn import BOUNDED_TURNS
from app.domain.workbench.source_tasks import PROGRAM_TRIAL, PROGRAM_TURN

_BOUNDED_ORIGINS = ", ".join(
    "'" + origin.replace("'", "''") + "'" for origin in (*BOUNDED_TURNS, PROGRAM_TRIAL)
)


def retired_task(alias: str) -> str:
    return f"""(({alias}.profile_id = 'FIND_EXPERT' and coalesce({alias}.profile_version,'1') in ('1','2','3','4'))
        or (coalesce({alias}.pack_source,'') in ('knowlab-test','knowmart')
            and not jsonb_exists(coalesce({alias}.pack_snapshot, '{{}}'::jsonb), 'runtime_contract')))"""


def retired_session(alias: str) -> str:
    return f"""(exists (select 1 from workbench_tasks rt where rt.session_id={alias}.id and {retired_task("rt")})
        and not exists (select 1 from workbench_tasks ct where ct.session_id={alias}.id and not {retired_task("ct")}))"""


def visible_session_entry(alias: str) -> str:
    # In a mixed thread old runtime frames may carry no task id. Only attributed
    # current entries can be disclosed there. Untouched threads retain all frames.
    return f"""(not exists (select 1 from workbench_tasks rt where rt.session_id={alias}.session_id and {retired_task("rt")})
        or exists (select 1 from workbench_tasks ct where ct.id={alias}.task_id and not {retired_task("ct")}))"""


def _trial_scope(session: str, project: str) -> str:
    # A missing origin cannot turn an actual trial into a personal conversation.
    return f"""(exists (select from workbench_test_cases bound where bound.session_id={session})
        or exists (select from workbench_projects trial where trial.id={project} and trial.purpose='knowlab-test'))"""


def trial_task(alias: str) -> str:
    return f"""(coalesce({alias}.pack_source, '') in ('knowlab-test', 'formal-test')
        or {_trial_scope(alias + ".session_id", alias + ".project_id")}
        or exists(select from workbench_test_cases bound where bound.task_id={alias}.id))"""


def internal_or_retired_task(alias: str) -> str:
    return f"({retired_task(alias)} or {alias}.pack_source in ({_BOUNDED_ORIGINS},'{PROGRAM_TURN}'))"


def hidden_task(alias: str) -> str:
    return f"({trial_task(alias)} or {internal_or_retired_task(alias)})"


def trial_session(alias: str) -> str:
    return f"""(coalesce({alias}.origin, '')='knowlab-test'
        or {_trial_scope(alias + ".id", alias + ".project_id")})"""


def internal_or_retired_session(alias: str) -> str:
    return f"({retired_session(alias)} or coalesce({alias}.origin,'') in ({_BOUNDED_ORIGINS}))"


def hidden_session(alias: str) -> str:
    return f"({trial_session(alias)} or {internal_or_retired_session(alias)})"


def program_trial_scope(task: str, session: str) -> str:
    """Only the program receipt and its usage can open this internal scope."""
    return f"""({task}.pack_source='{PROGRAM_TRIAL}' AND {task}.profile_id='{PROGRAM_TRIAL}'
        AND {session}.origin='{PROGRAM_TRIAL}' AND {task}.project_id IS NULL
        AND {session}.project_id IS NULL AND {session}.id={task}.session_id
        AND {task}.owner_actor_id={session}.owner_actor_id
        AND NOT {trial_task(task)} AND NOT {trial_session(session)})"""


def session_view(row: Any) -> dict[str, Any]:
    # A chat can be associated with a project. Membership grants no file scope.
    result = dict(row)
    if result["kind"] == "chat":
        result.update(environment_id=None, project_root=None)
    return result


def owner_wait(alias: str, browser: bool) -> str:
    """Resolve the recipient and the original session, task and attempt together."""
    visibility = (
        f"and not {hidden_session('ws')} and {visible_session_entry(alias)}"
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
                {("and not " + hidden_task("wt")) if browser else ""}))
          and ({alias}.attempt_id is null or exists (
              select 1 from workbench_attempts wa
              where wa.id={alias}.attempt_id and wa.task_id={alias}.task_id
                and wa.session_id=ws.id))
    )"""


# Readable at its original step even when it cannot currently be answered.
ACTIONABLE = """(i.kind IN ('question','resource_permission') OR (i.kind='input' AND coalesce(i.prompt->'options','[]'::jsonb)='[]'::jsonb) OR NOT EXISTS (
    SELECT FROM workbench_tasks paused WHERE paused.id=i.task_id AND paused.paused_at IS NOT NULL))"""


def task_projection(browser: bool) -> str:
    if not browser:
        return "t.*"
    # The stored pointer is for reconciliation, including requests addressed to
    # a service. In browser views select only a current request for this owner.
    return f"""t.*, case when t.state='WAITING' then (
        select i.id from workbench_interactions i
        where i.task_id=t.id and i.session_id=t.session_id and i.status='pending'
          and (i.kind<>'resource_permission' or i.target_state_version is not null)
          and (i.expires_at is null or i.expires_at>statement_timestamp())
          and {owner_wait("i", True)}
        order by (not {ACTIONABLE}), i.expires_at nulls last, i.created_at, i.id limit 1
    ) end as visible_interaction_id"""


def task_row(record: Any) -> dict[str, Any]:
    row = dict(record)
    if "visible_interaction_id" in row:
        row["active_interaction_id"] = row.pop("visible_interaction_id")
    return row


def visible_delegation(alias: str) -> str:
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
          and not {hidden_task("mt")} and not {hidden_session("ms")} and mp.purpose<>'knowlab-test'
    )"""


def visible_browser_event() -> str:
    # The opening event carries the reply token. Guard the stream and replay
    # with the same recipient rule as the list, drill-down and decision.
    return f"""{visible_session_entry("e")}
        and e.event_type not in ('method/delegationAssigned', 'method/delegationReceipt',
                                 'method/delegationDisposition', 'method/delegationLateReceipt')
        and (e.event_type<>'expert/delegation' or {visible_delegation("e")})
        and (e.event_type not like 'interaction/%' or exists (
            select 1 from workbench_interactions wi
            where wi.session_id=e.session_id and wi.id::text=e.payload->>'interaction_id'
              and {owner_wait("wi", True)}
        ))"""


def business_activity(browser_view: bool) -> str:
    # Evaluate historical and new events under today's visibility. A read,
    # thread setup, token report or retry heartbeat must never advance a row.
    visibility = "and " + visible_browser_event() if browser_view else ""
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
