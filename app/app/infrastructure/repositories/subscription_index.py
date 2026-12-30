"""Only a current owner can find a duty. Reading never calls the wake routine."""

from hashlib import sha256
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.center_subscriptions import (
    Subscription,
    SubscriptionPage,
    View,
)
from app.domain.workbench.packs import FIND_EXPERT
from app.domain.workbench.states import TASK_TERMINAL, TaskState
from app.infrastructure.workbench.owner_visibility import hidden_session, hidden_task

_VISIBLE = text(f"""
WITH duties AS (
    SELECT d.origin, d.xmin::text AS version, t.project_id, left(p.title,200) AS name,
           d.config->>'interval_hours' AS hours, d.next_at, d.current_match,
           current_task.updated_at, current_task.state AS latest,
           CASE WHEN p.archived_at IS NOT NULL OR s.archived_at IS NOT NULL
                     THEN 'archived'
                WHEN d.paused THEN 'paused'
                WHEN d.problem IS NOT NULL THEN 'problem'
                WHEN d.approved IS NULL AND d.config->'output' IS DISTINCT FROM 'null'::jsonb
                     THEN 'awaiting_output'
                ELSE 'active' END AS state
      FROM workbench_expert_duties d
      JOIN workbench_tasks t ON t.id=d.origin
      JOIN workbench_tasks current_task ON current_task.id=d.current_match
      JOIN workbench_projects p ON p.id=t.project_id
      JOIN workbench_sessions s ON s.id=t.session_id AND s.project_id=p.id
     WHERE p.owner_actor_id=:owner AND s.owner_actor_id=:owner
       AND t.owner_actor_id=:owner AND current_task.owner_actor_id=:owner
       AND current_task.project_id=p.id AND p.purpose='user' AND s.kind='expert'
       AND t.profile_id=:profile AND t.profile_version=:profile_version
       AND NOT {hidden_session("s")} AND NOT {hidden_task("t")}
       AND NOT {hidden_task("current_task")}
), candidates AS (
  SELECT *,CASE WHEN state='active' THEN next_at END AS window_at
    FROM duties WHERE CASE CAST(:view AS text)
      WHEN 'active' THEN state='active'
      WHEN 'expiring' THEN false
      WHEN 'history' THEN state='archived'
      WHEN 'attention' THEN state IN ('paused','problem','awaiting_output')
      ELSE origin=:start END
), ordered AS (
    SELECT *,row_number() OVER (ORDER BY window_at NULLS LAST, origin) AS pos
      FROM candidates
)
SELECT * FROM ordered WHERE CAST(:start AS uuid) IS NULL OR
  pos >= (SELECT pos FROM ordered WHERE origin=:start)
 ORDER BY pos LIMIT :size
""")


async def read_subscriptions(
    session: AsyncSession,
    actor: UUID,
    view: View | None,
    limit: int,
    start: UUID | None,
) -> SubscriptionPage:
    rows = await session.execute(
        _VISIBLE,
        dict(
            owner=actor,
            view=view,
            start=start,
            size=limit,
            profile=FIND_EXPERT.profile_id,
            profile_version=FIND_EXPERT.version,
        ),
    )
    items = []
    for row in rows:
        latest = (
            "finished"
            if row.latest == TaskState.SUCCEEDED
            else ("stopped" if row.latest in TASK_TERMINAL else "in_progress")
        )
        basis = (
            row.origin,
            row.current_match,
            row.version,
            row.project_id,
            row.name,
            row.hours,
            row.state,
            row.next_at,
            row.updated_at,
            row.latest,
        )
        items.append(
            Subscription(
                item_id=row.origin,
                project_id=row.project_id,
                revision=sha256(repr(basis).encode()).hexdigest(),
                name=row.name,
                kind="project",
                version=None,
                state=row.state,
                next_at=row.window_at,
                expires_at=None,
                latest_at=row.updated_at,
                latest=latest,
                interval_hours=int(row.hours),
            )
        )
    return SubscriptionPage(items=items)


async def project_duty(
    session: AsyncSession, actor: UUID, project: UUID | None, origin: UUID
) -> Subscription | None:
    page = await read_subscriptions(session, actor, None, 1, origin)
    if page.items and (project is None or page.items[0].project_id == project):
        return page.items[0]
    return None
