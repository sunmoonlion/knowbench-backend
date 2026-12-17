"""Accept one bounded question. There is no work execution path in this receiver."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from hmac import compare_digest
from uuid import UUID, uuid4, uuid5

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.runtime_issue import Reply
from app.application.dto.service_handoff import (
    Address,
    EvidenceReply,
    Receipt,
    Referral,
    ScopedRequest,
    Stop,
    Update,
    proof,
)
from app.application.dto.shared_preferences import identity_digest
from app.application.dto.visit_snapshot import Visitor
from app.application.errors.exceptions import ConcurrencyConflictError, NotFoundError
from app.infrastructure.repositories.visit_position import check_followup
from app.infrastructure.workbench import runtime_issues as issues
from app.infrastructure.workbench.issue_evidence import record_reply
from app.infrastructure.workbench.issue_step import step_facts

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


async def _origin(db: AsyncSession, req: Referral | ScopedRequest):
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
        facts=json.dumps(
            await step_facts(db, owner.actor_id, req.link.key, task.state_version)
            if task
            else {}
        ),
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
                       observed_state,observed_at,location_kind,location_id,location_version,facts)
                VALUES(:key,:owner,:category,:task,:revision,:step,:attempt,:state,:observed,:kind,:location,:version,CAST(:facts AS jsonb))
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


def _bind(row, body: ScopedRequest):
    if not compare_digest(row.digest, body.digest) or row.address != body.model_dump(
        mode="json", include=set(Address.model_fields)
    ):
        raise NotFoundError()


async def stop(db: AsyncSession, body: ScopedRequest) -> Receipt:
    # Never propagate this request to tasks, approvals or execution.
    key = body.issue
    row = await issues._one(
        db,
        """
        SELECT r.*,a.issuer,a.subject FROM runtime_service r
        JOIN runtime_issue i ON r.issue_id=i.id JOIN auth_user a ON a.id=i.owner_id
        WHERE r.source='knowservice' AND r.work=:work AND r.revision=:revision
          AND r.issue_id=:issue AND :seen BETWEEN r.start_revision AND i.revision
        FOR UPDATE OF r
    """,
        work=body.work,
        revision=body.revision,
        issue=key,
        seen=body.observed,
    )
    _bind(row, body)
    if not compare_digest(identity_digest(row.issuer, row.subject), body.owner_digest):
        raise NotFoundError()
    if row.stop:
        if row.stop != body.operation:
            raise ConcurrencyConflictError(code="withdrawal_changed")
        return await read(db, body.work, body.revision, body.observed)
    try:
        owner = await _origin(db, body)
    except NotFoundError:
        owner = None
    issue = await issues._one(
        db, "SELECT * FROM runtime_issue WHERE id=:key FOR UPDATE", key=key
    )
    decision = await db.scalar(
        text("""
        SELECT min(revision) FROM runtime_issue_event
        WHERE issue_id=:issue AND revision>:start AND action IN ('close','cancel','decline')
    """),
        dict(issue=key, start=row.start_revision),
    )
    version = decision or issue.revision
    if decision or issue.closed_at:
        outcome = "decided"
    elif not owner or owner.actor_id != issue.owner_id:
        outcome = "changed"
    elif await db.scalar(
        text("""
        SELECT EXISTS(SELECT FROM runtime_issue_source WHERE issue_id=:issue
                       AND source<>'knowservice')
         OR EXISTS(SELECT FROM runtime_service WHERE issue_id=:issue AND work<>:work)
    """),
        dict(issue=key, work=body.work),
    ):
        outcome = "shared"
    else:
        closed = await issues._one(
            db,
            """
          UPDATE runtime_issue SET closed_at=clock_timestamp(),revision=revision+1,
                assignment_id=NULL,assignee=NULL,assigned_until=NULL
          WHERE id=:key AND closed_at IS NULL RETURNING *
        """,
            key=key,
        )
        await issues._event(
            db,
            closed,
            "cancel",
            actor=owner.actor_id,
            operation=body.operation,
            digest=sha256(body.model_dump_json().encode()).hexdigest(),
        )
        version = closed.revision
        await db.execute(
            text("""
           INSERT INTO runtime_issue_feedback(issue_id,revision,message,next_step)
           VALUES(:key,:version,'本人已撤回本项核对。','原工作不变，可回服务单查回执。')
        """),
            dict(key=key, version=version),
        )
        outcome = "stopped"
    await db.execute(
        text("""
        UPDATE runtime_service SET stop=:operation,stop_result=:outcome,
           stop_revision=:version,stop_at=clock_timestamp()
        WHERE work=:work AND revision=:revision
    """),
        dict(
            operation=body.operation,
            version=version,
            outcome=outcome,
            work=body.work,
            revision=body.revision,
        ),
    )
    return await read(db, body.work, body.revision, body.observed)


async def respond(db: AsyncSession, body: EvidenceReply) -> Receipt:
    row = await issues._one(
        db,
        """
        SELECT r.address,r.digest,r.start_revision FROM runtime_service r
          JOIN runtime_issue_event e ON e.issue_id=r.issue_id
          JOIN runtime_issue_feedback f ON f.issue_id=e.issue_id AND f.revision=e.revision
        WHERE r.source='knowservice' AND r.work=:work AND r.revision=:rev
          AND r.issue_id=:issue AND e.revision>r.start_revision AND e.revision<=:seen
          AND f.evidence_id=:evidence AND e.action='ask' AND f.piece IS NULL
        """,
        work=body.work,
        rev=body.revision,
        issue=body.issue,
        seen=body.observed,
        evidence=body.evidence,
    )
    _bind(row, body)
    owner = await _origin(db, body)
    reply = Reply(
        operation_id=body.operation,
        evidence_id=body.evidence,
        revision=body.observed,
        message=body.message,
        unavailable=body.unavailable,
    )
    digest = sha256(body.model_dump_json().encode()).hexdigest()
    await record_reply(db, owner.actor_id, body.issue, reply, digest)
    return await read(db, body.work, body.revision, body.observed)


async def read(db: AsyncSession, work: UUID, revision: int, after: int) -> Receipt:
    row = await issues._one(
        db,
        """
        SELECT r.*,coalesce((SELECT min(e.revision) FROM runtime_issue_event e
            WHERE e.issue_id=r.issue_id AND e.revision>r.start_revision AND e.action IN ('decline','close','cancel')),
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
            SELECT e.id,e.revision,e.action,e.created_at,e.operation_id,f.message,f.next_step,f.evidence_id,prior.pending
            FROM runtime_issue_event e LEFT JOIN runtime_issue_feedback f USING(issue_id,revision)
            LEFT JOIN LATERAL (
              SELECT CASE WHEN p.action='ask' THEN q.evidence_id END AS pending
              FROM runtime_issue_event p JOIN runtime_issue_feedback q USING(issue_id,revision)
              WHERE p.issue_id=e.issue_id AND p.assignment_id=e.prior_assignment
                 AND p.revision>:start AND p.revision<e.revision
                 AND p.action IN ('ask','answer','withdraw')
              ORDER BY p.revision DESC LIMIT 1
            ) prior ON e.prior_assignment IS NOT NULL
            WHERE e.issue_id=:issue AND e.revision>:after AND e.revision<=:current
            ORDER BY e.revision LIMIT 30
        """),
            dict(
                issue=row.issue_id,
                after=max(after, row.start_revision),
                start=row.start_revision,
                current=row.current,
            ),
        )
        for item in result.mappings():
            public = item.action in {
                "ask",
                "withdraw",
                "finding",
                "close",
                "decline",
                "cancel",
            }
            action = item.action if public else "tracked"
            evidence = item.evidence_id if public else None
            confirmation = None
            if item.action == "answer":
                action, evidence = "answered", item.evidence_id
                confirmation = proof(work, evidence, item.operation_id)
            elif item.pending:
                action, evidence = "released", item.pending
            events.append(
                Update(
                    event=item.id,
                    revision=item.revision,
                    at=item.created_at,
                    action=action,
                    confirmation=confirmation,
                    message=item.message if public else None,
                    next_step=item.next_step if public else None,
                    evidence=evidence,
                )
            )
    return Receipt(
        address=Address.model_validate(row.address),
        digest=row.digest,
        refusal=row.refusal,
        issue=row.issue_id,
        start=row.start_revision,
        current=row.current,
        stop=Stop(
            operation=row.stop,
            outcome=row.stop_result,
            at=row.stop_at,
            revision=row.stop_revision,
        )
        if row.stop
        else None,
        received=row.received,
        events=events,
    )
