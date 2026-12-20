"""Assignment authority. These reads never start or resume a task."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4

from pydantic import ValidationError as ModelError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.relationship import AccountRef, ConflictCheck
from app.application.dto.runtime_issue import (
    Acknowledgement,
    Category,
    Change,
    Claim,
    ClaimHistory,
    CommandClaim,
    ContinuationCheck,
    ContinuationState,
    Cursor,
    DefinitionStatus,
    Feedback,
    Handover,
    History,
    Inspection,
    Overview,
    Page,
    Queue,
    ServiceOrigin,
)
from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    ForbiddenError,
    NotFoundError,
)
from app.application.workbench import collaboration_runtime
from app.application.workbench.session_service import SessionService
from app.domain.security import Principal
from app.domain.security.staff_policy import VERSION
from app.domain.workbench.ai_roles import RoleUnavailable
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.states import TASK_TERMINAL
from app.infrastructure.external.relationship import verify_relationship
from app.infrastructure.workbench.issue_approvals import check_reported_approvals
from app.infrastructure.workbench.issue_step import step_number
from app.infrastructure.workbench.owner_visibility import hidden_session, hidden_task
from app.infrastructure.workbench.repository import WorkbenchRepository

ROLE = "knowbench.runtime"
# Link by original owner AND task. A subsequent reassignment of the underlying
# work must never silently transfer an issue or disclose a different user's data.
BINDING = f"""
    JOIN auth_user u ON u.id=i.owner_id AND u.active AND u.surface='web' AND (
        EXISTS (SELECT 1 FROM workbench_tasks t JOIN workbench_sessions s
                ON s.id=t.session_id AND s.owner_actor_id=i.owner_id
                WHERE t.id=i.task_id AND t.owner_actor_id=i.owner_id
                AND NOT {hidden_session("s")} AND NOT {hidden_task("t")} AND s.archived_at IS NULL
                AND (s.project_id IS NULL OR EXISTS (SELECT FROM workbench_projects p
                    WHERE p.id=s.project_id AND p.owner_actor_id=i.owner_id)))
        OR (i.location_kind='project' AND EXISTS (
            SELECT FROM workbench_projects p WHERE p.id=i.location_id
            AND p.owner_actor_id=i.owner_id AND p.purpose='user' AND p.archived_at IS NULL))
        OR (i.location_kind IN ('conversation','interaction') AND EXISTS (
            SELECT FROM workbench_sessions s
            WHERE ((i.location_kind='conversation' AND s.id=i.location_id) OR
                (i.location_kind='interaction' AND EXISTS (
                    SELECT FROM workbench_interactions a WHERE a.id=i.location_id AND a.session_id=s.id)))
            AND s.owner_actor_id=i.owner_id AND s.archived_at IS NULL AND NOT {hidden_session("s")}
            AND (s.project_id IS NULL OR EXISTS (SELECT FROM workbench_projects p
              WHERE p.id=s.project_id AND p.owner_actor_id=i.owner_id AND p.purpose='user' AND p.archived_at IS NULL))))
        OR (i.turn_request_id IS NOT NULL AND (i.source_session IS NULL OR EXISTS (
                SELECT 1 FROM workbench_turn_requests r JOIN workbench_sessions s ON s.id=r.session_id
                WHERE r.owner_actor_id=i.owner_id AND r.request_id=i.turn_request_id::text
                AND s.owner_actor_id=i.owner_id AND s.id=i.source_session AND NOT {hidden_session("s")}
                AND s.archived_at IS NULL AND (s.project_id IS NULL OR EXISTS (
                    SELECT 1 FROM workbench_projects p WHERE p.id=s.project_id AND p.owner_actor_id=i.owner_id))
        )))
    )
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
        claimed=row["closed_at"] is None
        and row["assigned_until"] is not None
        and row["assigned_until"] > datetime.now(UTC),
        received_at=row["received_at"],
    )


async def _task(db, owner, task):
    return await _one(
        db,
        f"""
        SELECT t.state,t.state_version,t.active_attempt_id,t.current_step,t.updated_at,t.active_interaction_id,s.agent_target
        FROM workbench_tasks t JOIN workbench_sessions s ON s.id=t.session_id
        WHERE t.owner_actor_id=:owner AND s.owner_actor_id=:owner AND t.id=:task
          AND NOT {hidden_session("s")} AND NOT {hidden_task("t")} AND s.archived_at IS NULL
          AND (s.project_id IS NULL OR EXISTS(SELECT FROM workbench_projects p
              WHERE p.id=s.project_id AND p.owner_actor_id=:owner))
    """,
        owner=owner,
        task=task,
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
            role=ROLE if operation and action not in ("answer", "cancel") else None,
            policy=VERSION
            if operation and action not in ("answer", "cancel")
            else None,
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
              SELECT id,assignment_id FROM runtime_issue WHERE closed_at IS NULL AND {where}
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
        "i.closed_at IS NULL",
        "i.assignee=:actor AND i.assigned_until>clock_timestamp()"
        if queue == "mine"
        else "i.assignee IS NULL",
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


def receipt_view(row, values: dict) -> dict:
    # Older reports recorded only a session and turn number. Keep the stored
    # snapshot unchanged and never promote a later receipt into that snapshot.
    if (
        values.get("usage") == "reported"
        and row.facts.get("usage_basis") != "execution"
    ):
        return {**values, "usage": "unknown"}
    return values


async def feedback(db, row, *, staff: bool = False, available: bool = True):
    entries = (
        await db.execute(
            text("""
        SELECT f.*,e.action,e.created_at,e.assignment_id FROM runtime_issue_feedback f
        JOIN runtime_issue_event e USING(issue_id,revision) WHERE f.issue_id=:id ORDER BY revision
    """),
            dict(id=row.id),
        )
    ).mappings()
    result = []
    pending = None
    for item in entries:
        current = bool(row.assignment_id and item.assignment_id == row.assignment_id)
        # Consent covers the receiving assignment, never its successor.
        restricted = (staff and not current and item.action == "answer") or (
            not available and item.action in ("ask", "answer", "withdraw")
        )
        if item.action == "ask" and current:
            pending = item.evidence_id
        if item.action in ("withdraw", "answer", "close", "cancel"):
            pending = None
        if not available and restricted:
            continue
        result.append(
            Feedback(
                revision=item.revision,
                action=item.action,
                at=item.created_at,
                restricted=restricted,
                evidence_id=None if restricted else item.evidence_id,
                message=None if restricted else item.message,
                next_step=None if restricted else item.next_step,
                piece=None if restricted else item.piece,
                fragment=None
                if restricted or item.fragment is None
                else receipt_view(row, item.fragment),
                unavailable=not restricted and item.unavailable,
            )
        )
    if (
        not available
        or row.closed_at
        or not row.assigned_until
        or row.assigned_until <= datetime.now(UTC)
    ):
        pending = None
    return result, pending


_CLAIMS_PER_PAGE = 5


async def _claim_history(
    db: AsyncSession, receipt, before: int | None
) -> ClaimHistory | None:
    # Hold the command row across this read. A replaced route or a neighbour
    # in the same sandbox cannot supply this request's claims or host reply.
    matching = await db.scalar(
        text("""
        SELECT c.id FROM workbench_commands c
        JOIN workbench_turn_requests r ON r.command_id=c.id AND r.session_id=c.session_id
        JOIN workbench_sessions s ON s.id=c.session_id AND s.owner_actor_id=r.owner_actor_id
        JOIN workbench_session_events e ON e.session_id=c.session_id AND e.cursor=r.cursor
        WHERE c.id=:command_id AND c.kind='turn.start'
            AND r.owner_actor_id=:owner_actor_id AND r.request_id=:request_id
            AND r.session_id=:session_id AND r.cursor=:cursor
            AND c.agent_target=s.agent_target AND c.sandbox_id=s.sandbox_id
            AND c.payload->>'request_id'=r.request_id
            AND e.event_type='turn/requested' AND e.payload->>'command_id'=c.id::text
            AND e.payload->>'request_id'=r.request_id
            AND e.payload->'agent_dispatch'=c.payload->'agent_dispatch'
            AND e.payload->>'text' IS NOT DISTINCT FROM c.payload->>'text'
            AND c.status=:command_status
        FOR SHARE OF c
    """),
        receipt,
    )
    if not matching:
        return None
    rows = (
        (
            await db.execute(
                text("""
        SELECT h.ordinal,h.claimed_at,h.dispatch_started_at,h.closed_at,h.recovered_at,
               coalesce(h.outcome, CASE WHEN h.dispatch_started_at IS NOT NULL THEN 'dispatching'
                                       ELSE 'claimed' END) AS state,
               p.generation<>h.generation AS changed_generation,
               h.owner_actor_id=:owner_actor_id AND h.session_id=:session_id AND h.request_id=:request_id
                 AND h.agent_target=c.agent_target AND h.sandbox_id=c.sandbox_id AS bound
        FROM workbench_turn_claims h JOIN workbench_commands c ON c.id=h.command_id
        LEFT JOIN workbench_turn_claims p ON p.command_id=h.command_id AND p.ordinal=h.ordinal-1
            AND p.owner_actor_id=h.owner_actor_id AND p.session_id=h.session_id AND p.request_id=h.request_id
            AND p.sandbox_id=h.sandbox_id AND p.agent_target=h.agent_target
        WHERE h.command_id=:command_id AND (CAST(:before AS bigint) IS NULL OR h.ordinal<:before)
        ORDER BY h.ordinal DESC LIMIT :limit
    """),
                dict(**receipt, before=before, limit=_CLAIMS_PER_PAGE + 1),
            )
        )
        .mappings()
        .all()
    )
    if not all(r.bound for r in rows):
        return None
    items = [
        CommandClaim.model_validate({k: r[k] for k in CommandClaim.model_fields})
        for r in rows[:_CLAIMS_PER_PAGE]
    ]
    return ClaimHistory(
        acknowledgement="received"
        if receipt["ack_count"] == 1 and receipt["turn_id"]
        else "ambiguous"
        if receipt["ack_count"]
        else "unknown",
        items=items,
        before=items[-1].ordinal if len(rows) > _CLAIMS_PER_PAGE else None,
    )


async def _continuation(
    db: AsyncSession, issue, before_claim: int | None = None
) -> ContinuationCheck:
    """Re-read a bound issue only. Keep the report and attachment immutable."""
    repo = WorkbenchRepository(db, browser_view=True)
    now = datetime.now(UTC)
    runtime = collaboration_runtime.runtime
    claims = None

    def result(state: ContinuationState, definition: DefinitionStatus = "unknown"):
        return ContinuationCheck(
            checked_at=now, state=state, definition=definition, claims=claims
        )

    state: ContinuationState
    if issue.turn_request_id:
        if not issue.source_session:
            return result("unverified")
        receipt = await repo.accepted_request(
            str(issue.owner_id), str(issue.turn_request_id)
        )
        if (
            not receipt
            or receipt["session_id"] != issue.source_session
            or str(receipt["command_id"]) != issue.facts.get("command_id")
            or str(receipt["cursor"]) != issue.facts.get("cursor")
        ):
            return result("unverified")
        claims = await _claim_history(db, receipt, before_claim)
        if claims is None:
            return result("unverified")
        status = SessionService._turn_receipt(receipt, progress=True)["status"]
        if status == "finished":
            return result("returned")
        if status == "cancelled":
            return result("cancelled")
        if status == "verification_required" or receipt["interrupt_state"] == "check":
            return result("check")
        if receipt["operation_id"]:
            return result("stopping")
        if status == "started":
            return result("started")
        if status == "project_hold":
            return result("project_hold")
        if status == "device_hold":
            return result("device_hold")
        if status == "version_hold":
            return result("version_hold", "unavailable")
        if receipt["dispatch_state"] != "ready":
            return result("check")
        if receipt["command_status"] == "claimed":
            return result("claimed")
        target, original = receipt["command_target"], receipt["requested_version"]
        if not original or not target:
            return result("unverified")
        state = "queued"
    else:
        task = await _task(db, issue.owner_id, issue.task_id)
        if task.state in TASK_TERMINAL:
            return result("task_closed")
        if (
            task.state_version != issue.task_revision
            or task.current_step != issue.step_index
            or task.active_attempt_id != issue.attempt_id
        ):
            return result("changed")
        if task.active_interaction_id:
            return result("awaiting")
        if task.active_attempt_id:
            return result("attempt")
        try:
            prior, paused = await collaboration_runtime.assignment_for(
                repo, str(issue.task_id)
            )
            if (
                not prior
                or prior.definition_id != task.agent_target
                or prior.agent_id is not None
            ):
                return result("unverified")
            if prior.ai_role is not None or prior.role_version is not None:
                prior.require_role()
            runtime.select(prior, target=task.agent_target)
        except (ModelError, StaleStateVersion):
            return result("unverified")
        except (RoleUnavailable, collaboration_runtime.AgentUnavailable):
            return result("version_hold", "unavailable")
        state = "paused" if paused else "pending"
        target, original = prior.definition_id, prior.definition_version
    active = runtime.default
    if not active or target != active.definition_id:
        return result("unverified")
    if original == active.version:
        return result(state, "original")
    if any(
        d.definition_id == target and d.version == original for d in runtime.retained
    ):
        return result(state, "retained")
    if original in active.compatible_from:
        return result(state, "compatible")
    return result("version_hold", "unavailable")


async def service_origin(db, row) -> ServiceOrigin | None:
    sources = (
        (
            await db.execute(
                text("""
      SELECT source FROM runtime_issue_source WHERE issue_id=:id AND actor_id=:owner
    """),
                dict(id=row.id, owner=row.owner_id),
            )
        )
        .scalars()
        .all()
    )
    if "knowservice" not in sources:
        return None
    return ServiceOrigin(
        kind=row.location_kind or "task",
        key=row.location_id or row.task_id,
        can_decline=all(s == "knowservice" for s in sources)
        and not row.closed_at
        and not await db.scalar(
            text("""
           SELECT 1 WHERE (SELECT count(DISTINCT work) FROM runtime_service WHERE issue_id=:id)>1
           OR EXISTS (SELECT FROM runtime_issue_feedback WHERE issue_id=:id AND revision>
              (SELECT max(start_revision) FROM runtime_service WHERE issue_id=:id))
         """),
            dict(id=row.id),
        ),
    )


async def inspect_issue(
    db: AsyncSession,
    staff: Principal,
    issue_id: UUID,
    assignment: UUID | None = None,
    action="inspect",
    *,
    before_claim: int | None = None,
    current_assignment: UUID | None = None,
) -> Inspection:
    actor = _runtime(staff)
    async with db.begin():
        first = await _lookup(db, issue_id, actor)
        if (
            first.assignee != actor
            or (assignment and first.assignment_id != assignment)
            or (current_assignment and first.assignment_id != current_assignment)
            or (
                before_claim is not None
                and (not current_assignment or not first.turn_request_id)
            )
        ):
            raise NotFoundError()
    await _verify(db, first, staff, action)
    async with db.begin():
        _runtime(staff)
        row = await _lookup(db, issue_id, actor, lock=True)
        _unchanged(first, row)
        history = await db.execute(
            text("""
            SELECT action, revision,created_at FROM runtime_issue_event WHERE issue_id=:id
            ORDER BY revision
        """),
            dict(id=issue_id),
        )
        entries, pending = await feedback(db, row, staff=True)
        explanations = (
            (
                await db.execute(
                    text("""
            SELECT explanation FROM runtime_issue_source WHERE issue_id=:id AND actor_id=:owner
              AND explanation IS NOT NULL ORDER BY recorded_at,operation_id
        """),
                    dict(id=issue_id, owner=row.owner_id),
                )
            )
            .scalars()
            .all()
        )
        continuation = (
            await _continuation(db, row, before_claim)
            if action == "inspect" and assignment is None and row.location_id is None
            else None
        )
        approval_check = (
            await check_reported_approvals(db, row)
            if action == "inspect" and assignment is None and row.location_id is None
            else None
        )
        _runtime(staff)
        if row.assigned_until <= datetime.now(UTC):
            raise NotFoundError()
        return Inspection(
            service=await service_origin(db, row),
            approval_check=approval_check,
            continuation=continuation,
            source_session=row.source_session,
            turn_request_id=row.turn_request_id,
            facts={
                key: value
                for key, value in receipt_view(row, row.facts).items()
                if key
                in {
                    "revision",
                    "attempt_id",
                    "command_id",
                    "cursor",
                    "dispatch",
                    "acknowledged",
                    "message",
                    "usage",
                }
            },
            execution=row.facts.get("execution"),
            explanations=list(explanations),
            feedback=entries,
            pending=pending,
            closed=row.closed_at is not None,
            summary=_summary(row),
            assignment_id=row.assignment_id,
            valid_until=row.assigned_until,
            task_id=row.task_id,
            attempt_id=row.attempt_id,
            step_number=step_number(row),
            task_revision=row.task_revision,
            observed_state=row.observed_state,
            observed_at=row.observed_at,
            history=[
                History(action=h.action, revision=h.revision, at=h.created_at)
                for h in history
            ],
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
        if first.closed_at:
            raise ConcurrencyConflictError(code="issue_closed")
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
