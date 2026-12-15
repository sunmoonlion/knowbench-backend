"""Private registrations only. No work item, model, memory or resource access."""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.personal_agent import (
    Action,
    Change,
    Directory,
    PageCursor,
    PersonalAgent,
    Profile,
    Receipt,
    Reference,
    State,
)
from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    ForbiddenError,
    NotFoundError,
)
from app.domain.security import Principal

_PAGE = 20
_ACTIONS: dict[State, list[Action]] = {
    "configured": ["edit", "copy", "disable"],
    "disabled": ["edit", "copy", "restore", "retire"],
    "retired": [],
}
_CURRENT = """
    SELECT a.agent_id, a.created_at, a.updated_at, a.revision, r.generation,
           r.name, r.duty, r.scenes, r.state
    FROM workbench_personal_agents a JOIN workbench_personal_revisions r
        USING (owner_id,agent_id,revision)
    WHERE a.owner_id=:owner
"""


async def _owner(db: AsyncSession, user: Principal, *, write: bool = False) -> UUID:
    if (
        user.actor_type != "user"
        or user.surface != "web"
        or user.app != "knowbench"
        or not user.actor_id
        or not user.session_epoch
    ):
        raise ForbiddenError()
    # Serialize this owner's edits and receipts, including two simultaneous creates.
    lock = " FOR UPDATE" if write else " FOR SHARE"
    actor = await db.scalar(
        text(
            """
        SELECT id FROM auth_user WHERE id=:id AND active AND session_epoch=:epoch
        AND issuer=:issuer AND subject=:subject AND surface='web' AND organization='sunmoonai'
    """
            + lock
        ),
        dict(
            id=user.actor_id,
            epoch=user.session_epoch,
            issuer=user.issuer,
            subject=user.subject,
        ),
    )
    if actor is None or user.expires_at <= datetime.now(UTC):
        raise ForbiddenError()
    return user.actor_id


def _view(row) -> PersonalAgent:
    return PersonalAgent(
        agent_id=row.agent_id,
        revision=row.revision,
        created_at=row.created_at,
        updated_at=row.updated_at,
        generation=row.generation,
        state=row.state,
        profile=Profile(name=row.name, duty=row.duty, scenes=row.scenes),
        actions=_ACTIONS[row.state],
    )


async def directory(
    db: AsyncSession,
    user: Principal,
    query: str = "",
    state: State | None = None,
    page: PageCursor | None = None,
) -> Directory:
    async with db.begin():
        owner = await _owner(db, user)
        sql = _CURRENT
        params: dict[str, object] = dict(owner=owner, limit=_PAGE + 1)
        if query.strip():
            sql += " AND (strpos(lower(r.name),lower(:term))>0 OR strpos(lower(r.duty),lower(:term))>0)"
            params["term"] = query.strip()
        if state:
            sql += " AND r.state=:state"
            params["state"] = state
        if page:
            sql += " AND (a.updated_at,a.agent_id)<(:at,:after)"
            params.update(at=page.at, after=page.after)
        sql += " ORDER BY a.updated_at DESC,a.agent_id DESC LIMIT :limit"
        rows = (await db.execute(text(sql), params)).all()
        items = [_view(r) for r in rows[:_PAGE]]
        more = (
            PageCursor(at=items[-1].updated_at, after=items[-1].agent_id)
            if len(rows) > _PAGE
            else None
        )
        return Directory(items=items, next=more)


async def _current(db: AsyncSession, owner: UUID, agent: UUID) -> PersonalAgent:
    row = (
        await db.execute(
            text(_CURRENT + " AND a.agent_id=:agent"), dict(owner=owner, agent=agent)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError()
    return _view(row)


async def detail(db: AsyncSession, user: Principal, agent: UUID) -> PersonalAgent:
    async with db.begin():
        return await _current(db, await _owner(db, user), agent)


async def _receipt(
    db: AsyncSession,
    owner: UUID,
    action: Action,
    operation_id: UUID,
    digest: bytes | None = None,
) -> Receipt | None:
    row = (
        await db.execute(
            text("""
        SELECT agent_id,revision,digest FROM workbench_personal_revisions
        WHERE owner_id=:owner AND action=:action AND operation_id=:op
    """),
            dict(owner=owner, action=action, op=operation_id),
        )
    ).one_or_none()
    if row is None:
        return None
    if digest is not None and row.digest != digest:
        raise ConcurrencyConflictError(
            "Different operation payload", "agent_operation_conflict"
        )
    return Receipt(
        operation_id=operation_id,
        action=action,
        saved=Reference(agent_id=row.agent_id, revision=row.revision),
        current=await _current(db, owner, row.agent_id),
    )


async def receipt(
    db: AsyncSession, user: Principal, action: Action, operation_id: UUID
) -> Receipt:
    async with db.begin():
        found = await _receipt(db, await _owner(db, user), action, operation_id)
        if not found:
            raise NotFoundError()
        return found


async def change(db: AsyncSession, user: Principal, body: Change) -> Receipt:
    digest = sha256(body.model_dump_json().encode()).digest()
    async with db.begin():
        owner = await _owner(db, user, write=True)
        action = body.action
        prior = await _receipt(db, owner, action, body.operation_id, digest)
        if prior:
            return prior
        original = await _current(db, owner, body.agent_id) if body.agent_id else None
        if original and (
            original.revision != body.expected_revision
            or action not in original.actions
        ):
            raise ConcurrencyConflictError(
                "Review the current identity", "agent_revision_conflict"
            )

        if original is None or action == "copy":
            agent, rev, generation = uuid4(), 1, 1
            state: State = "configured"
            await db.execute(
                text("""
                INSERT INTO workbench_personal_agents(owner_id,agent_id,revision)
                VALUES (:owner,:agent,1)
            """),
                dict(owner=owner, agent=agent),
            )
        else:
            agent, rev = original.agent_id, original.revision + 1
            generation = original.generation + int(action == "disable")
            state = original.state
            if action == "disable":
                state = "disabled"
            elif action == "restore":
                state = "configured"
            elif action == "retire":
                state = "retired"
            await db.execute(
                text("""
                UPDATE workbench_personal_agents SET revision=:rev,updated_at=statement_timestamp()
                WHERE owner_id=:owner AND agent_id=:agent
            """),
                dict(owner=owner, agent=agent, rev=rev),
            )

        # Copy only the whitelisted descriptive fields and manual entry choices.
        profile = body.profile
        if not profile:
            assert original
            profile = original.profile
        await db.execute(
            text("""
            INSERT INTO workbench_personal_revisions
            (owner_id,agent_id,revision,generation,name,duty,scenes,state,action,
             operation_id,digest,source_id,source_revision)
            VALUES (:owner,:agent,:rev,:generation,:name,:duty,:scenes,:state,:action,
                    :op,:digest,:source,:source_revision)
        """),
            dict(
                owner=owner,
                agent=agent,
                rev=rev,
                generation=generation,
                name=profile.name,
                duty=profile.duty,
                scenes=profile.scenes,
                state=state,
                action=action,
                op=body.operation_id,
                digest=digest,
                source=body.agent_id if action == "copy" else None,
                source_revision=body.expected_revision if action == "copy" else None,
            ),
        )
        if action in {"disable", "restore", "retire"}:
            await db.execute(
                text("""
                INSERT INTO workbench_personal_notices(owner_id,agent_id,revision)
                VALUES (:owner,:agent,:rev)
            """),
                dict(owner=owner, agent=agent, rev=rev),
            )
        return Receipt(
            operation_id=body.operation_id,
            action=action,
            saved=Reference(agent_id=agent, revision=rev),
            current=await _current(db, owner, agent),
        )
