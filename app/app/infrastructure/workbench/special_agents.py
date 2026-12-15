"""Register platform drafts under confirmed, non-transferable responsibilities."""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.special_agent import (
    Assignment,
    Change,
    Cursor,
    Detail,
    Directory,
    Item,
    Profile,
    Receipt,
    Reference,
)
from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    ForbiddenError,
    NotFoundError,
)
from app.domain.security import Principal
from app.domain.security.staff_policy import VERSION

_PAGE = 20
_CURRENT = """
    SELECT r.agent_id,r.assignment_id,r.revision,r.profile,r.action,r.saved_at
    FROM workbench_special_agents a JOIN workbench_special_revisions r
        USING(agent_id,revision)
    WHERE r.assignment_id=ANY(CAST(:scopes AS uuid[]))
"""


async def withdraw(db: AsyncSession, actor: UUID):
    """An observed role loss cannot be undone by reselecting a job later."""
    async with db.begin():
        await db.execute(
            text("""
            UPDATE workbench_special_assignments SET withdrawn_at=clock_timestamp()
            WHERE responsible=:actor AND withdrawn_at IS NULL AND valid_until>clock_timestamp()
        """),
            dict(actor=actor),
        )


async def _scopes(
    db: AsyncSession, staff: Principal, *, write: bool = False
) -> dict[UUID, Assignment]:
    if (
        staff.actor_type != "user"
        or staff.surface != "admin"
        or staff.app != "knowbench"
        or staff.roles != ("knowbench.runtime",)
        or not staff.actor_id
        or not staff.session_epoch
    ):
        raise ForbiddenError()
    # Serialize saves, including simultaneous first requests, on the operator.
    lock = " FOR UPDATE" if write else " FOR SHARE"
    params = dict(
        actor=staff.actor_id,
        epoch=staff.session_epoch,
        issuer=staff.issuer,
        subject=staff.subject,
        policy=VERSION,
    )
    current = await db.scalar(
        text(
            """
        SELECT id FROM auth_user WHERE id=:actor AND surface='admin'
            AND organization='sunmoon-staff' AND active AND session_epoch=:epoch
            AND issuer=:issuer AND subject=:subject
    """
            + lock
        ),
        params,
    )
    if current is None or staff.expires_at <= datetime.now(UTC):
        raise ForbiddenError()
    rows = (
        await db.execute(
            text("""
        SELECT assignment_id,app,business_id,business_name,responsible,valid_until
        FROM workbench_special_assignments WHERE responsible=:actor AND epoch=:epoch
            AND issuer=:issuer AND subject=:subject AND policy=:policy
            AND withdrawn_at IS NULL AND valid_from<=clock_timestamp() AND valid_until>clock_timestamp()
        ORDER BY app,business_name,assignment_id FOR SHARE
    """),
            params,
        )
    ).mappings()
    return {
        r.assignment_id: Assignment.model_validate(r)
        for r in rows
        if r.valid_until > datetime.now(UTC)
    }


def _item(row) -> Item:
    return Item(
        agent_id=row.agent_id,
        assignment_id=row.assignment_id,
        revision=row.revision,
        name=row.profile["name"],
        saved_at=row.saved_at,
    )


async def directory(
    db: AsyncSession,
    staff: Principal,
    assignment: UUID | None = None,
    page: Cursor | None = None,
) -> Directory:
    async with db.begin():
        scopes = await _scopes(db, staff)
        if assignment and assignment not in scopes:
            raise ForbiddenError(code="assignment_changed")
        params: dict[str, object] = dict(
            scopes=[assignment] if assignment else list(scopes), limit=_PAGE + 1
        )
        sql = _CURRENT
        if page:
            sql += " AND (a.updated_at,a.agent_id)<(:at,:after)"
            params.update(at=page.at, after=page.after)
        rows = (
            await db.execute(
                text(sql + " ORDER BY a.updated_at DESC,a.agent_id DESC LIMIT :limit"),
                params,
            )
        ).all()
        items = [_item(row) for row in rows[:_PAGE]]
        more = (
            Cursor(at=items[-1].saved_at, after=items[-1].agent_id)
            if len(rows) > _PAGE
            else None
        )
        return Directory(assignments=list(scopes.values()), items=items, next=more)


async def _detail(
    db: AsyncSession, assignment: UUID, agent: UUID, *, lock: bool = False
) -> Detail:
    sql = _CURRENT + " AND a.agent_id=:agent" + (" FOR UPDATE OF a" if lock else "")
    row = (
        await db.execute(text(sql), dict(scopes=[assignment], agent=agent))
    ).one_or_none()
    if not row:
        raise NotFoundError()
    profile = Profile.model_validate(row.profile)
    return Detail(
        **_item(row).model_dump(),
        profile=profile,
        action=row.action,
        missing=[k for k, v in profile.model_dump().items() if not v],
    )


async def detail(
    db: AsyncSession, staff: Principal, assignment: UUID, agent: UUID
) -> Detail:
    async with db.begin():
        if assignment not in await _scopes(db, staff):
            raise ForbiddenError(code="assignment_changed")
        return await _detail(db, assignment, agent)


async def _receipt(
    db: AsyncSession, scope: Assignment, op: UUID, digest: bytes | None = None
) -> Receipt | None:
    row = (
        await db.execute(
            text("""
        SELECT agent_id,revision,assignment_id,digest,action FROM workbench_special_revisions
        WHERE operator_id=:actor AND operation_id=:op
    """),
            dict(actor=scope.responsible, op=op),
        )
    ).one_or_none()
    if not row:
        return None
    if row.assignment_id != scope.assignment_id or (
        digest is not None and digest != row.digest
    ):
        if digest is None:
            raise NotFoundError()
        raise ConcurrencyConflictError("Request changed", "special_operation_conflict")
    return Receipt(
        operation_id=op,
        action=row.action,
        saved=Reference(agent_id=row.agent_id, revision=row.revision),
        current=await _detail(db, scope.assignment_id, row.agent_id),
    )


async def receipt(
    db: AsyncSession, staff: Principal, assignment: UUID, op: UUID
) -> Receipt:
    async with db.begin():
        scope = (await _scopes(db, staff)).get(assignment)
        if not scope:
            raise ForbiddenError(code="assignment_changed")
        result = await _receipt(db, scope, op)
        if not result:
            raise NotFoundError()
        return result


async def save(db: AsyncSession, staff: Principal, change: Change) -> Receipt:
    digest = sha256(change.model_dump_json().encode()).digest()
    async with db.begin():
        scope = (await _scopes(db, staff, write=True)).get(change.assignment_id)
        if not scope:
            raise ForbiddenError(code="assignment_changed")
        existing = await _receipt(db, scope, change.operation_id, digest)
        if existing:
            return existing
        agent, revision, profile = uuid4(), 1, change.profile
        source = None
        if change.agent_id:
            current = await _detail(db, scope.assignment_id, change.agent_id, lock=True)
            if current.revision != change.expected_revision:
                raise ConcurrencyConflictError(
                    "Revision changed", "special_revision_conflict"
                )
            if change.action == "edit":
                agent, revision = current.agent_id, current.revision + 1
            else:
                # Reuse descriptive constraints only. Delivery and budget require fresh review.
                source = current.agent_id
                profile = current.profile.model_copy(
                    update={"delivery": "", "budget_reference": ""}
                )
        assert profile is not None
        saved_at = await db.scalar(text("SELECT clock_timestamp()"))
        if saved_at is None or min(scope.valid_until, staff.expires_at) <= saved_at:
            raise ForbiddenError(code="assignment_changed")
        params = dict(
            agent=agent,
            app=scope.app,
            business=scope.business_id,
            revision=revision,
            assignment=scope.assignment_id,
            actor=scope.responsible,
            action=change.action,
            op=change.operation_id,
            digest=digest,
            source=source,
            source_revision=change.expected_revision if source else None,
            profile=profile.model_dump_json(),
            at=saved_at,
        )
        if revision == 1:
            await db.execute(
                text("""
                INSERT INTO workbench_special_agents(agent_id,app,business_id,revision,updated_at)
                VALUES (:agent,:app,:business,:revision,:at)
            """),
                params,
            )
        else:
            await db.execute(
                text("""
                UPDATE workbench_special_agents SET revision=:revision,updated_at=:at WHERE agent_id=:agent
            """),
                params,
            )
        await db.execute(
            text("""
            INSERT INTO workbench_special_revisions (agent_id,app,business_id,revision,assignment_id,
                operator_id,action,operation_id,digest,source_id,source_revision,profile,saved_at)
            VALUES (:agent,:app,:business,:revision,:assignment,:actor,:action,:op,:digest,:source,
                :source_revision,CAST(:profile AS jsonb),:at)
        """),
            params,
        )
        await db.execute(
            text("""
            INSERT INTO workbench_special_notices(agent_id,revision) VALUES (:agent,:revision)
        """),
            params,
        )
        return Receipt(
            operation_id=change.operation_id,
            action=change.action,
            saved=Reference(agent_id=agent, revision=revision),
            current=await _detail(db, scope.assignment_id, agent),
        )
