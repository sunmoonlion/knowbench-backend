"""Current owner visibility is shared with the workbench, including on resume."""

from hashlib import sha256
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.center_pending import Location, Page, Pending
from app.application.errors.exceptions import ConcurrencyConflictError, NotFoundError
from app.infrastructure.workbench.owner_visibility import ACTIONABLE, owner_wait

_VISIBLE = f"""
    SELECT i.id, i.created_at, i.expires_at, i.kind, i.session_id, s.project_id,
           left(p.title,80) AS project, s.state_version, i.target_state_version,
           i.task_id, i.attempt_id, i.subject_digest
    FROM workbench_interactions i JOIN workbench_sessions s ON s.id=i.session_id
    LEFT JOIN workbench_projects p ON p.id=s.project_id
    WHERE s.owner_actor_id=:owner AND (p.id IS NULL OR p.purpose='user')
        AND i.status='pending' AND (i.expires_at IS NULL OR i.expires_at>statement_timestamp())
        AND {owner_wait("i", True)} AND {ACTIONABLE}
"""


def _summary(row) -> Pending:
    category = row.kind
    if category == "tool_approval":
        category = "approval"
    if category not in ("approval", "input", "question", "resource_permission"):
        category = "other"
    # No prompt, event body, response token or customer material is fetched.
    revision = sha256(
        repr(
            (
                row.id,
                row.session_id,
                row.project_id,
                row.state_version,
                row.task_id,
                row.attempt_id,
                row.target_state_version,
                row.subject_digest,
                row.kind,
                row.expires_at,
                row.project,
            )
        ).encode()
    ).hexdigest()
    return Pending(
        item_id=row.id,
        revision=revision,
        category=category,
        project=row.project,
        due_at=row.expires_at,
        created_at=row.created_at,
    )


async def list_pending(
    db: AsyncSession, owner: UUID | None, after: UUID | None, limit: int
) -> Page:
    if not owner:
        if after:
            raise ConcurrencyConflictError()
        return Page(items=[], more=False)
    # A removed or reassigned anchor cannot act as an offset into another owner's rows.
    result = await db.execute(
        text(f"""WITH visible AS ({_VISIBLE}), ordered AS (
        SELECT v.*, row_number() OVER (
            ORDER BY expires_at NULLS LAST,
                     CASE WHEN expires_at IS NULL THEN created_at END DESC,id
        ) AS rank FROM visible v
    ), anchor AS (
        SELECT CASE WHEN CAST(:after AS uuid) IS NULL THEN 0
            ELSE max(rank) FILTER (WHERE id=CAST(:after AS uuid)) END AS position
        FROM ordered
    )
    SELECT o.*,a.position FROM anchor a LEFT JOIN ordered o
    ON o.rank>a.position AND o.rank<=a.position+:n ORDER BY o.rank
    """),
        dict(owner=owner, after=after, n=limit + 1),
    )
    rows = result.all()
    if rows[0].position is None:
        raise ConcurrencyConflictError()
    return Page(
        items=[_summary(row) for row in rows[:limit] if row.id], more=len(rows) > limit
    )


async def locate_pending(db: AsyncSession, owner: UUID | None, item: UUID) -> Location:
    if not owner:
        raise NotFoundError()
    row = (
        await db.execute(
            text(_VISIBLE + " AND i.id=:item"), dict(owner=owner, item=item)
        )
    ).one_or_none()
    if not row:
        raise NotFoundError()
    return Location(
        item=_summary(row), session_id=row.session_id, project_id=row.project_id
    )
