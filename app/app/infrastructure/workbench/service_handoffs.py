"""Accept one bounded question. There is no work execution path in this receiver."""

from datetime import UTC, datetime
from hmac import compare_digest
from uuid import UUID, uuid4, uuid5

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.service_handoff import Address, Receipt, Referral, Update
from app.application.dto.shared_preferences import identity_digest
from app.application.dto.visit_snapshot import Visitor
from app.application.errors.exceptions import ConcurrencyConflictError, NotFoundError
from app.infrastructure.repositories.visit_position import check_followup
from app.infrastructure.workbench import runtime_issues as issues

# Only these four references can enter the runtime queue. Neither a contact
# number nor a service identity grants access to the original or its attachments.
ORIGINS = {
    "project": ("workbench_projects x", "x", "x.archived_at IS NULL"),
    "conversation": ("workbench_sessions x", "x", "x.archived_at IS NULL"),
    "task": (
        "workbench_tasks x JOIN workbench_sessions s ON s.id=x.session_id",
        "x,s",
        "s.archived_at IS NULL",
    ),
    "interaction": (
        "workbench_interactions x JOIN workbench_sessions s ON s.id=x.session_id",
        "s,x",
        "s.archived_at IS NULL",
    ),
}


async def _origin(db: AsyncSession, req: Referral):
    link = req.link
    source, tables, active = ORIGINS[link.kind]
    ref = tables[0]
    user = await issues._one(
        db,
        f"""
        SELECT u.id,u.issuer,u.subject FROM {source} JOIN auth_user u ON u.id={ref}.owner_actor_id
         AND u.active AND u.surface='web'
        WHERE x.id=:key AND {active}
        FOR SHARE OF u,{tables}
    """,
        key=link.key,
    )
    if not compare_digest(identity_digest(user.issuer, user.subject), req.owner_digest):
        raise NotFoundError()
    owner = Visitor(user.id, user.issuer, user.subject)
    if await check_followup(owner, link.kind, link.key, db=db) != link:
        raise NotFoundError()
    return owner


async def _register(db: AsyncSession, req: Referral, declined: UUID | None):
    if req.link.kind not in ORIGINS:
        return None, "unsupported"
    is_task = req.link.kind == "task"
    try:
        owner = await _origin(db, req)
        task = await issues._task(db, owner.actor_id, req.link.key) if is_task else None
    except NotFoundError:
        return None, "changed"
    new = uuid4()
    args = dict(
        key=new,
        owner=owner.actor_id,
        category=req.category,
        task=req.link.key if task else None,
        revision=task.state_version if task else None,
        step=task.current_step if task else None,
        attempt=task.active_attempt_id if task else None,
        state=task.state if task else "location_verified",
        observed=task.updated_at if task else datetime.now(UTC),
        kind=None if task else req.link.kind,
        location=None if task else req.link.key,
        version=None if task else req.link.revision,
    )
    if declined is not None:
        row = await issues._one(
            db,
            """
            UPDATE runtime_issue SET revision=revision+1,closed_at=NULL,assignee=NULL,
                assignment_id=NULL,assigned_until=NULL
            WHERE id=:key AND owner_id=:owner AND closed_at IS NOT NULL
             AND EXISTS (SELECT FROM runtime_issue_event e WHERE e.issue_id=runtime_issue.id
                        AND e.revision=runtime_issue.revision AND e.action='decline')
            RETURNING *
        """,
            key=declined,
            owner=owner.actor_id,
        )
    else:
        await db.execute(
            text("""
            INSERT INTO runtime_issue(id,owner_id,category,task_id,task_revision,step_index,attempt_id,
                       observed_state,observed_at,location_kind,location_id,location_version)
                VALUES(:key,:owner,:category,:task,:revision,:step,:attempt,:state,:observed,:kind,:location,:version)
            ON CONFLICT DO NOTHING
        """),
            args,
        )
        row = await issues._one(
            db,
            """
            SELECT * FROM runtime_issue WHERE owner_id=:owner AND category=:category AND
             ((task_id=:task AND task_revision=:revision) OR
              (location_kind=:kind AND location_id=:location AND location_version=:version AND closed_at IS NULL))
            FOR UPDATE
        """,
            **args,
        )
        if row.closed_at:
            return None, "ended"
        if row.id != new:
            row = await issues._one(
                db,
                """
                UPDATE runtime_issue SET revision=revision+1 WHERE id=:id RETURNING *
            """,
                id=row.id,
            )
    await db.execute(
        text("""
        INSERT INTO runtime_issue_source(source,actor_id,operation_id,issue_id,explanation,request_digest)
        VALUES ('knowservice',:owner,:work,:issue,:question,:digest)
    """),
        dict(
            owner=owner.actor_id,
            work=uuid5(req.work, str(req.revision)),
            issue=row.id,
            question=req.question,
            digest=req.digest(),
        ),
    )
    await issues._event(db, row, "report", actor=owner.actor_id)
    return row, None


async def receive(db: AsyncSession, req: Referral) -> Receipt:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
        dict(key=f"knowservice:{req.work}"),
    )
    prior = (
        (
            await db.execute(
                text("""
        SELECT * FROM runtime_service WHERE source='knowservice' AND work=:work
        ORDER BY revision DESC LIMIT 1
    """),
                dict(work=req.work),
            )
        )
        .mappings()
        .first()
    )
    if prior and req.revision <= prior.revision:
        previous = await read(db, req.work, req.revision, 0)
        if previous.digest != req.digest():
            raise ConcurrencyConflictError(code="referral_changed")
        return previous
    declined = None
    if prior:
        before = Address.model_validate(prior.address)
        if (
            req.revision != prior.revision + 1
            or req.ticket != before.ticket
            or req.link != before.link
            or req.category != before.category
        ):
            raise ConcurrencyConflictError(code="already_referred")
        if prior.issue_id:
            declined = await db.scalar(
                text("""
              SELECT i.id FROM runtime_issue i JOIN runtime_issue_event e
                ON i.id=e.issue_id AND i.revision=e.revision
              WHERE i.id=:key AND i.closed_at IS NOT NULL AND e.action='decline'
            """),
                dict(key=prior.issue_id),
            )
            if (
                not declined
                or req.model_copy(update={"revision": prior.revision}).digest()
                == prior.digest
            ):
                raise ConcurrencyConflictError(code="already_referred")
    elif req.revision != 1:
        raise ConcurrencyConflictError(code="missing_referral")
    row, reason = await _register(db, req, declined)
    await db.execute(
        text("""
        INSERT INTO runtime_service(source,work,revision,address,digest,refusal,issue_id,start_revision)
        VALUES('knowservice',:work,:revision,cast(:address as jsonb),:digest,:reason,:issue,:start)
    """),
        dict(
            work=req.work,
            revision=req.revision,
            address=req.address().model_dump_json(),
            digest=req.digest(),
            reason=reason,
            issue=row.id if row else None,
            start=row.revision if row else None,
        ),
    )
    return await read(db, req.work, req.revision, 0)


async def read(db: AsyncSession, work: UUID, revision: int, after: int) -> Receipt:
    row = await issues._one(
        db,
        """
        SELECT r.*,coalesce((SELECT min(e.revision) FROM runtime_issue_event e
            WHERE e.issue_id=r.issue_id AND e.revision>r.start_revision AND e.action IN ('decline','close')),
            i.revision) AS current FROM runtime_service r LEFT JOIN runtime_issue i ON i.id=r.issue_id
        WHERE source='knowservice' AND work=:work AND r.revision=:revision
    """,
        work=work,
        revision=revision,
    )
    events = []
    if row.issue_id:
        result = await db.execute(
            text("""
            SELECT e.id,e.revision,e.action,e.created_at,f.message,f.next_step,f.evidence_id
            FROM runtime_issue_event e LEFT JOIN runtime_issue_feedback f USING(issue_id,revision)
            WHERE e.issue_id=:issue AND e.revision>:after AND e.revision<=:current
            ORDER BY e.revision LIMIT 30
        """),
            dict(
                issue=row.issue_id,
                after=max(after, row.start_revision),
                current=row.current,
            ),
        )
        for item in result.mappings():
            public = item.action in {"ask", "withdraw", "finding", "close", "decline"}
            events.append(
                Update(
                    event=item.id,
                    revision=item.revision,
                    at=item.created_at,
                    action=item.action if public else "tracked",
                    message=item.message if public else None,
                    next_step=item.next_step if public else None,
                    evidence=item.evidence_id if public else None,
                )
            )
    return Receipt(
        address=Address.model_validate(row.address),
        digest=row.digest,
        refusal=row.refusal,
        issue=row.issue_id,
        start=row.start_revision,
        current=row.current,
        received=row.received,
        events=events,
    )
