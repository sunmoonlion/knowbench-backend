"""Assignment authority. These reads never start or resume a task."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.relationship import AccountRef, ConflictCheck
from app.application.dto.runtime_issue import (
    Acknowledgement,
    Category,
    Change,
    Claim,
    Cursor,
    Handover,
    History,
    Inspection,
    Overview,
    Page,
    Queue,
    Report,
    Reports,
)
from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    ForbiddenError,
    NotFoundError,
)
from app.domain.security import Principal
from app.domain.security.staff_policy import VERSION
from app.infrastructure.external.relationship import verify_relationship
from app.infrastructure.workbench.repository import _test_task

ROLE = "knowbench.runtime"
# Link by original owner AND task. A subsequent reassignment of the underlying
# work must never silently transfer an issue or disclose a different user's data.
BINDING = f"""
    JOIN workbench_tasks t ON t.id=i.task_id AND t.owner_actor_id=i.owner_id
    JOIN workbench_sessions s ON s.id=t.session_id AND s.owner_actor_id=i.owner_id
        AND s.origin IS DISTINCT FROM 'knowlab-test'
    JOIN auth_user u ON u.id=i.owner_id AND u.active AND u.surface='web'
        AND NOT {_test_task("t")}
"""


async def _one(db: AsyncSession, query: str, **args):
    row = (await db.execute(text(query), args)).mappings().first()
    if row is None:
        raise NotFoundError()
    return row


def _ack(row) -> Acknowledgement:
    return Acknowledgement(
        issue_id=row["id"],
        category=row["category"],
        claimed=row["assigned_until"] is not None
        and row["assigned_until"] > datetime.now(UTC),
        received_at=row["received_at"],
    )


async def _task(db, owner, task):
    return await _one(
        db,
        f"""
        SELECT t.state,t.state_version,t.active_attempt_id,t.current_step,t.updated_at
        FROM workbench_tasks t JOIN workbench_sessions s ON s.id=t.session_id
        WHERE t.owner_actor_id=:owner AND s.owner_actor_id=:owner AND t.id=:task
          AND s.origin IS DISTINCT FROM 'knowlab-test' AND NOT {_test_task("t")}
    """,
        owner=owner,
        task=task,
    )


async def reports(db: AsyncSession, owner: UUID, task: UUID) -> Reports:
    current = await _task(db, owner, task)
    rows = await db.execute(
        text("""
        SELECT * FROM runtime_issue WHERE owner_id=:owner AND task_id=:task
        ORDER BY received_at DESC,id
    """),
        dict(owner=owner, task=task),
    )
    return Reports(
        task_revision=current.state_version, items=[_ack(r) for r in rows.mappings()]
    )


async def _event(
    db,
    issue,
    action,
    *,
    actor=None,
    operation=None,
    digest=None,
    prior=None,
    reason=None,
    check=None,
    target_check=None,
):
    await db.execute(
        text("""
        WITH recorded AS (
          INSERT INTO runtime_issue_event
            (id,issue_id,revision,action,actor_id,role,policy,operation_id,request_digest,
             prior_assignment,assignment_id,assignee,reason,check_id,target_check_id)
          VALUES (:id,:issue,:revision,:action,:actor,:role,:policy,:op,:digest,
             :prior,:assignment,:assignee,:reason,:check,:target_check)
          RETURNING id
        )
        INSERT INTO runtime_issue_notice(event_id) SELECT id FROM recorded
    """),
        dict(
            id=uuid4(),
            issue=issue.id,
            revision=issue.revision,
            action=action,
            actor=actor,
            role=ROLE if operation else None,
            policy=VERSION if operation else None,
            op=operation,
            digest=digest,
            prior=prior,
            assignment=issue.assignment_id,
            assignee=issue.assignee,
            reason=reason,
            check=check,
            target_check=target_check,
        ),
    )


async def _serialize(db, actor, op):
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
        {"key": f"runtime-issue/{actor}/{op}"},
    )


async def report(
    db: AsyncSession, owner: UUID, task: UUID, request: Report
) -> Acknowledgement:
    async with db.begin():
        await _serialize(db, owner, request.operation_id)
        current = await _task(db, owner, task)
        replay = (
            (
                await db.execute(
                    text("""
            SELECT i.* FROM runtime_issue_source e JOIN runtime_issue i ON e.issue_id=i.id
            WHERE e.source='workbench' AND e.actor_id=:owner AND e.operation_id=:op
        """),
                    dict(owner=owner, op=request.operation_id),
                )
            )
            .mappings()
            .first()
        )
        if replay:
            if (replay.task_id, replay.task_revision, replay.category) != (
                task,
                request.task_revision,
                request.category,
            ):
                raise ConcurrencyConflictError(code="report_conflict")
            return _ack(replay)
        if current.state_version != request.task_revision:
            raise ConcurrencyConflictError(code="task_changed")
        key = uuid4()
        await db.execute(
            text("""
            INSERT INTO runtime_issue
            (id,owner_id,task_id,task_revision,category,attempt_id,step_index,
             observed_state,observed_at)
            SELECT :id,:owner,id,state_version,:category,active_attempt_id,current_step,
                state,updated_at FROM workbench_tasks
            WHERE id=:task AND owner_actor_id=:owner AND state_version=:version
            ON CONFLICT (task_id,task_revision,category) DO NOTHING
        """),
            dict(
                id=key,
                owner=owner,
                task=task,
                version=request.task_revision,
                category=request.category,
            ),
        )
        issue = await _one(
            db,
            """
            SELECT * FROM runtime_issue WHERE task_id=:task AND owner_id=:owner
              AND task_revision=:revision AND category=:category
        """,
            owner=owner,
            task=task,
            revision=request.task_revision,
            category=request.category,
        )
        await db.execute(
            text("""
            INSERT INTO runtime_issue_source(source,actor_id,operation_id,issue_id)
            VALUES ('workbench',:owner,:op,:issue)
        """),
            dict(owner=owner, op=request.operation_id, issue=issue.id),
        )
        if issue.id == key:
            await _event(db, issue, "report", actor=owner)
        return _ack(issue)


def _summary(row) -> Overview:
    return Overview(
        issue_id=row.id,
        category=row.category,
        revision=row.revision,
        received_at=row.received_at,
        due_at=row.due_at,
        queue="available" if row.assignee is None else "mine",
    )


def _runtime(staff: Principal):
    if (
        staff.surface != "admin"
        or staff.app != "knowbench"
        or staff.roles != (ROLE,)
        or staff.actor_id is None
        or staff.expires_at <= datetime.now(UTC)
    ):
        raise ForbiddenError()
    return staff.actor_id


async def release(
    db: AsyncSession, actor: UUID | None = None, *, conflict: UUID | None = None
):
    """Revocation and expiry close only the old pending assignment."""
    action = "conflict" if conflict else "revoked" if actor else "expired"
    where = "assignee=:actor" if actor else "assigned_until<=clock_timestamp()"
    if conflict:
        where += " AND assignment_id=:conflict"
    async with db.begin():
        rows = await db.execute(
            text(f"""
            WITH old AS (
              SELECT id,assignment_id FROM runtime_issue WHERE {where}
              ORDER BY id FOR UPDATE
            )
            UPDATE runtime_issue i SET assignee=NULL,assignment_id=NULL,
                assigned_until=NULL,revision=revision+1 FROM old
            WHERE i.id=old.id RETURNING i.*,old.assignment_id AS prior
        """),
            dict(actor=actor, conflict=conflict),
        )
        for row in rows.mappings():
            await _event(db, row, action, prior=row.prior)


async def queue_page(
    db: AsyncSession,
    staff: Principal,
    queue: Queue,
    *,
    category: Category | None,
    issue_id: UUID | None,
    since: datetime | None,
    cursor: Cursor | None,
    limit: int,
) -> Page:
    actor = _runtime(staff)
    await release(db)
    clauses = [
        "i.assignee=:actor AND i.assigned_until>clock_timestamp()"
        if queue == "mine"
        else "i.assignee IS NULL"
    ]
    params: dict[str, object] = dict(actor=actor, cap=limit + 1)
    for key, value, cond in [
        ("type", category, "i.category=:type"),
        ("id", issue_id, "i.id=:id"),
        ("since", since, "i.received_at>=:since"),
    ]:
        if value is not None:
            clauses.append(cond)
            params[key] = value
    if cursor:
        clauses.append("""(coalesce(i.due_at, 'infinity'::timestamptz),i.id)
          > (coalesce(CAST(:due AS timestamptz),'infinity'::timestamptz),:after)""")
        params.update(due=cursor.due_at, after=cursor.issue_id)
    result = await db.execute(
        text(f"""
        SELECT i.id,i.category,i.revision,i.received_at,i.due_at,i.assignee
        FROM runtime_issue i {BINDING} WHERE {" AND ".join(clauses)}
        ORDER BY i.due_at NULLS LAST,i.id LIMIT :cap
    """),
        params,
    )
    rows = [_summary(row) for row in result.mappings()]
    last = rows[limit - 1] if len(rows) > limit else None
    return Page(
        items=rows[:limit],
        cursor=Cursor(issue_id=last.issue_id, due_at=last.due_at) if last else None,
    )


async def _lookup(db, issue_id, actor_id, *, lock=False):
    # Never expose another operator's work through guessed numbers.
    return await _one(
        db,
        f"""
        SELECT i.*,u.subject,u.issuer,u.organization,u.session_epoch
          FROM runtime_issue i {BINDING}
          WHERE i.id=:id AND (i.assignee IS NULL OR
            (i.assignee=:actor AND i.assigned_until>clock_timestamp()))
          {"FOR UPDATE OF i" if lock else ""}
    """,
        id=issue_id,
        actor=actor_id,
    )


async def _verify(db, issue, staff, action):
    actor = _runtime(staff)
    if actor == issue.owner_id:
        raise ForbiddenError()
    check = ConflictCheck(
        source="knowbench",
        issue=issue.id,
        revision=issue.revision,
        action=action,
        candidate=AccountRef(
            issuer=staff.issuer, organization="sunmoon-staff", subject=staff.subject
        ),
        reporter=AccountRef(
            issuer=issue.issuer, organization=issue.organization, subject=issue.subject
        ),
    )
    proof = await verify_relationship(check)
    if proof.result != "different":
        if issue.assignee == actor and proof.result == "same":
            await release(db, actor, conflict=issue.assignment_id)
        raise ForbiddenError(code="independent_review_required")
    return proof.check_id


def _unchanged(old, new):
    if (old.revision, old.assignment_id, old.session_epoch, old.owner_id) != (
        new.revision,
        new.assignment_id,
        new.session_epoch,
        new.owner_id,
    ):
        raise ConcurrencyConflictError(code="assignment_changed")


async def inspect_issue(
    db: AsyncSession,
    staff: Principal,
    issue_id: UUID,
    assignment: UUID | None = None,
    action="inspect",
) -> Inspection:
    actor = _runtime(staff)
    async with db.begin():
        first = await _lookup(db, issue_id, actor)
        if first.assignee != actor or (
            assignment and first.assignment_id != assignment
        ):
            raise NotFoundError()
    await _verify(db, first, staff, action)
    async with db.begin():
        _runtime(staff)
        row = await _lookup(db, issue_id, actor, lock=True)
        _unchanged(first, row)
        history = await db.execute(
            text("""
            SELECT action, created_at FROM runtime_issue_event WHERE issue_id=:id
            ORDER BY revision
        """),
            dict(id=issue_id),
        )
        return Inspection(
            summary=_summary(row),
            assignment_id=row.assignment_id,
            valid_until=row.assigned_until,
            task_id=row.task_id,
            attempt_id=row.attempt_id,
            step_index=row.step_index,
            task_revision=row.task_revision,
            observed_state=row.observed_state,
            observed_at=row.observed_at,
            history=[History(action=h.action, at=h.created_at) for h in history],
        )


async def assign(
    db: AsyncSession,
    staff: Principal,
    issue_id: UUID,
    change: Claim,
    *,
    target: Principal | None = None,
    recheck: Callable[[], Awaitable[None]] | None = None,
) -> Change:
    actor = _runtime(staff)
    action = "claim"
    recipient = staff
    if isinstance(change, Handover):
        action = "handover"
        if not target or target.actor_id != change.target or _runtime(target) == actor:
            raise ForbiddenError(code="target_unavailable")
        recipient = target
    digest = sha256(
        f"{issue_id}/{action}/{change.model_dump_json()}".encode()
    ).hexdigest()
    async with db.begin():
        first = await _lookup(db, issue_id, actor)
        if isinstance(change, Handover):
            if first.assignee != actor or first.assignment_id != change.assignment_id:
                raise ForbiddenError(code="assignment_changed")
        elif first.assignee and first.assignee != actor:
            raise NotFoundError()
    proof = await _verify(db, first, staff, action)
    receiver = await _verify(db, first, recipient, "receive") if target else None
    if recheck is not None:
        await recheck()
    async with db.begin():
        await _serialize(db, actor, change.operation_id)
        row = await _lookup(db, issue_id, actor, lock=True)
        previous = (
            await db.execute(
                text("""
            SELECT request_digest,revision,assignment_id FROM runtime_issue_event
            WHERE actor_id=:actor AND operation_id=:op
        """),
                dict(actor=actor, op=change.operation_id),
            )
        ).first()
        if previous:
            if (
                previous.request_digest != digest
                or previous.assignment_id != row.assignment_id
            ):
                raise ConcurrencyConflictError(code="operation_conflict")
            return Change(operation_id=change.operation_id, revision=previous.revision)
        _unchanged(first, row)
        if row.revision != change.revision or (action == "claim" and row.assignee):
            raise ConcurrencyConflictError(code="assignment_changed")
        _runtime(staff)
        assignee = _runtime(recipient)
        for subject in (staff, recipient) if target else (staff,):
            await _one(
                db,
                """
                SELECT id FROM auth_user WHERE id=:id AND active
                AND session_epoch=:epoch AND issuer=:iss AND subject=:sub
                AND surface='admin' AND organization='sunmoon-staff' FOR SHARE
            """,
                id=subject.actor_id,
                epoch=subject.session_epoch,
                iss=subject.issuer,
                sub=subject.subject,
            )
        updated = await _one(
            db,
            """
            UPDATE runtime_issue SET assignment_id=:assignment,assignee=:recipient,
                assigned_until=:until,revision=revision+1
            WHERE id=:issue AND revision=:revision AND :until>clock_timestamp()
            RETURNING *
        """,
            assignment=uuid4(),
            recipient=assignee,
            until=recipient.expires_at,
            issue=issue_id,
            revision=change.revision,
        )
        await _event(
            db,
            updated,
            action,
            actor=actor,
            operation=change.operation_id,
            digest=digest,
            prior=row.assignment_id,
            reason=getattr(change, "reason", None),
            check=proof,
            target_check=receiver,
        )
        return Change(operation_id=change.operation_id, revision=updated.revision)
