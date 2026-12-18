"""Single request ledger shared by the personal center and the staff desk."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text

from app.application.dto import mcp_intake as dto
from app.application.dto.relationship import AccountRef, ConflictCheck
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.security import Principal
from app.domain.security.staff_policy import VERSION
from app.domain.workbench.capabilities import digest
from app.infrastructure.external.relationship import verify_relationship

REVIEW = "knowbench.integration"
MANAGER = "knowbench.manager"
OPS = "knowbench.operations"
TABLE = "workbench_mcp_requests"
JOIN_USER = (
    " JOIN auth_user u ON u.id=r.owner_actor_id AND u.active AND u.surface='web' "
)
PROJECTION = """r.id request_id,r.revision,r.name,r.documentation,r.submitted_at,r.state,r.public_reason"""
STAFF_PROJECTION = (
    PROJECTION
    + """,r.owner_actor_id applicant,r.reviewer,r.service_id,
   (SELECT e.internal_note FROM workbench_mcp_events e
    WHERE e.request_id=r.id AND e.action IN ('accept','decline') LIMIT 1) internal_note"""
)


def actor(user: Principal, *, admin: bool = False) -> UUID:
    if (
        user.app != "knowbench"
        or user.surface != ("admin" if admin else "web")
        or not user.actor_id
        or user.expires_at <= datetime.now(UTC)
        or (admin and user.roles not in ((REVIEW,), (MANAGER,), (OPS,)))
    ):
        raise ForbiddenError()
    return user.actor_id


async def one(db, sql, **params):
    return (await db.execute(text(sql), params)).mappings().one_or_none()


async def receipt(db, who, operation, *, role, proof=None):
    if proof:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:op,118))"),
            {"op": str(who) + "/" + str(operation)},
        )
    row = await one(
        db,
        """SELECT request_id,operation_id,revision,action,request_digest,role FROM workbench_mcp_events
        WHERE actor_id=:who AND operation_id=:op""",
        who=who,
        op=operation,
    )
    if not row:
        return None
    if role != row.role and not proof:
        return None
    if proof and (role != row.role or proof != row.request_digest):
        raise AppException("operation_mismatch", 409)
    return dto.Receipt(
        request_id=row.request_id,
        operation_id=operation,
        revision=row.revision,
        action=row.action,
    )


async def record(
    db, who, role, row, body, proof, action, check=None, target_check=None
):
    params = dict(
        actor=who,
        role=role,
        policy=VERSION,
        operation=body.operation_id,
        proof=proof,
        action=action,
        request=row.id,
        revision=row.revision,
        reviewer=row.reviewer,
        service=row.service_id,
        note=getattr(body, "internal_note", None),
        check=check,
        target_check=target_check,
    )
    entry = await one(
        db,
        """INSERT INTO workbench_mcp_events(request_id,revision,actor_id,role,policy,operation_id,
            action,request_digest,reviewer,internal_note,service_id,check_id,target_check_id)
         VALUES (:request,:revision,:actor,:role,:policy,:operation,:action,:proof,:reviewer,:note,:service,:check,:target_check)
         RETURNING id""",
        **params,
    )
    audiences = {
        "submit": ["review"],
        "claim": ["owner"],
        "transfer": ["review"],
        "accept": ["owner", "operations"],
        "decline": ["owner"],
        "link": ["owner"],
    }[action]
    await db.execute(
        text(
            "INSERT INTO workbench_mcp_notices(event_id,audience) VALUES (:event,:audience)"
        ),
        [{"event": entry.id, "audience": audience} for audience in audiences],
    )
    return dto.Receipt(
        request_id=row.id,
        operation_id=body.operation_id,
        revision=row.revision,
        action=action,
    )


async def submit(db, user: Principal, body: dto.Submission):
    who = actor(user)
    proof = digest(["submit", body.model_dump(mode="json")])
    async with db.begin():
        saved = await receipt(db, who, body.operation_id, role="web", proof=proof)
        if saved:
            return saved
        row = await one(
            db,
            """INSERT INTO workbench_mcp_requests(owner_actor_id,name,documentation)
                VALUES (:owner,:name,:doc) RETURNING *""",
            owner=who,
            name=body.name,
            doc=body.documentation,
        )
        return await record(db, who, "web", row, body, proof, "submit")


def cursor(rows, limit):
    if len(rows) <= limit:
        return None
    last = rows[limit - 1]
    return dto.Cursor(submitted_at=last.submitted_at, request_id=last.request_id)


def filters(query, after, before):
    if (after is None) != (before is None):
        raise AppException("invalid_cursor", 422)
    extra = []
    params = {}
    if after is not None:
        extra.append("(r.submitted_at,r.id)<(:before,:after)")
        params.update(before=before, after=after)
    if query and query.strip():
        extra.append(
            "(strpos(lower(r.name),lower(:term))>0 OR r.id::text=lower(:term) OR strpos(lower(split_part(r.documentation,'/',3)),lower(:term))>0)"
        )
        params.update(term=query.strip())
    return extra, params


async def personal(
    db,
    user,
    availability,
    *,
    state=None,
    query=None,
    request=None,
    after=None,
    before=None,
    limit=15,
):
    extra, params = filters(query, after, before)
    extra.append("r.owner_actor_id=:owner")
    params["owner"] = actor(user)
    if request:
        extra.append("r.id=:request")
        params["request"] = request
    if state:
        extra.append("r.state=:state")
        params["state"] = state
    rows = (
        (
            await db.execute(
                text(f"""SELECT {PROJECTION},r.service_id FROM {TABLE} r
        WHERE {" AND ".join(extra)} ORDER BY r.submitted_at DESC,r.id DESC LIMIT :n"""),
                {**params, "n": limit + 1},
            )
        )
        .mappings()
        .all()
    )
    if request and not rows:
        raise NotFoundError()
    items = []
    for row in rows[:limit]:
        status = await availability(row.service_id) if row.state == "accepted" else None
        items.append(
            dto.Mine(
                **{
                    **row,
                    "service_id": row.service_id if status == "connectable" else None,
                    "availability": status,
                }
            )
        )
    return dto.PersonalPage(items=items, cursor=cursor(rows, limit))


def queue_filter(role, queue):
    queues = {
        REVIEW: {
            "mine": "r.state='reviewing' AND r.reviewer=:who",
            "unclaimed": "r.state='submitted'",
            "decided": "r.state IN ('accepted','declined') AND r.reviewer=:who",
        },
        MANAGER: {"assigned": "r.state='reviewing'"},
        OPS: {"accepted": "r.state='accepted'"},
    }
    sql = queues[role].get(queue)
    if not sql:
        raise ForbiddenError()
    return sql


def available(row, who, role) -> list[dto.Command]:
    if role == REVIEW:
        if row.state == "submitted":
            return ["claim"]
        if row.state == "reviewing" and row.reviewer == who:
            return ["transfer", "accept", "decline"]
    if role == MANAGER and row.state == "reviewing":
        return ["transfer"]
    if role == OPS and row.state == "accepted" and row.service_id is None:
        return ["link"]
    return []


async def desk(db, staff, *, queue, query=None, after=None, before=None, limit=15):
    who = actor(staff, admin=True)
    role = staff.roles[0]
    extra, params = filters(query, after, before)
    extra.append(queue_filter(role, queue))
    params.update(who=who, n=limit + 1)
    rows = (
        (
            await db.execute(
                text(f"""SELECT {STAFF_PROJECTION} FROM {TABLE} r {JOIN_USER}
      WHERE {" AND ".join(extra)} AND r.owner_actor_id<>:who
      ORDER BY r.submitted_at DESC,r.id DESC LIMIT :n"""),
                params,
            )
        )
        .mappings()
        .all()
    )
    items = [
        dto.StaffItem(
            **{**r, "internal_note": r.internal_note if role == REVIEW else None},
            actions=available(r, who, role),
        )
        for r in rows[:limit]
    ]
    return dto.Desk(items=items, cursor=cursor(rows, limit))


async def assigned(db, staff, request, *, lock=False):
    who = actor(staff, admin=True)
    row = await one(
        db,
        f"""SELECT r.*,u.issuer,u.subject,u.organization FROM {TABLE} r {JOIN_USER}
              WHERE r.id=:request AND r.owner_actor_id<>:who {"FOR UPDATE OF r" if lock else ""}""",
        request=request,
        who=who,
    )
    if not row or not available(row, who, staff.roles[0]):
        raise NotFoundError()
    return row


async def independent(row, staff, step):
    check = ConflictCheck(
        source="knowbench",
        issue=row.id,
        revision=row.revision,
        action=step,
        candidate=AccountRef(
            issuer=staff.issuer, organization="sunmoon-staff", subject=staff.subject
        ),
        reporter=AccountRef(
            issuer=row.issuer, organization=row.organization, subject=row.subject
        ),
    )
    proof = await verify_relationship(check)
    if proof.result != "different":
        raise ForbiddenError(code="independent_review_required")
    return proof.check_id


async def review(
    db, staff, request: UUID, body: dto.Review, *, service_by_id, check_staff, peer
):
    who = actor(staff, admin=True)
    role = staff.roles[0]
    proof = digest([role, str(request), body.model_dump(mode="json")])
    async with db.begin():
        saved = await receipt(db, who, body.operation_id, role=role, proof=proof)
        if saved:
            return saved
        row = await assigned(db, staff, request, lock=True)
        if row.revision != body.revision:
            raise AppException("request_changed", 409)
        action = body.action
        if action not in available(row, who, role):
            raise ForbiddenError()
        original = row.reviewer
        target = None
        target_check = None
        status = row.state
        reviewer = original
        service = row.service_id
        public_reason = row.public_reason
        if action == "link":
            spec = service_by_id(body.service_id)
            if not spec or spec.audience == "supply":
                raise NotFoundError()
            if (
                spec.revision != body.service_revision
                or spec.fingerprint != body.service_basis
            ):
                raise AppException("registration_changed", 409)
            service = body.service_id
        elif action == "transfer":
            if body.target in (original, who, row.owner_actor_id):
                raise ForbiddenError(code="invalid_recipient")
            target = await peer(body.target)
            if target.roles != (REVIEW,) or actor(target, admin=True) != body.target:
                raise ForbiddenError(code="target_unavailable")
            target_check = await independent(row, target, "receive")
            reviewer = body.target
        elif action == "claim":
            status = "reviewing"
            reviewer = who
        elif action in ("accept", "decline"):
            public_reason = body.public_reason
            status = "accepted" if action == "accept" else "declined"
        check = await independent(
            row,
            staff,
            {"claim": "claim", "transfer": "handover"}.get(action, "disposition"),
        )
        if target and await peer(body.target) != target:
            raise ForbiddenError(code="target_unavailable")
        await check_staff()
        new = await one(
            db,
            """UPDATE workbench_mcp_requests SET
            revision=revision+1,updated_at=clock_timestamp(),state=:state,public_reason=:reason,
            reviewer=:reviewer,service_id=:service
            WHERE id=:request AND revision=:revision AND reviewer IS NOT DISTINCT FROM :prior
            RETURNING *""",
            request=request,
            revision=body.revision,
            prior=original,
            state=status,
            reviewer=reviewer,
            reason=public_reason,
            service=service,
        )
        if not new:
            raise AppException("request_changed", 409)
        return await record(
            db, who, role, new, body, proof, action, check, target_check
        )


async def acknowledge(db, person, request, revision, *, admin):
    who = actor(person, admin=admin)
    if admin:
        role = person.roles[0]
        if role == MANAGER:
            raise ForbiddenError()
        audience = "operations" if role == OPS else "review"
        condition = (
            "r.state='accepted'"
            if role == OPS
            else "(r.state='submitted' OR r.reviewer=:actor)"
        )
    else:
        audience = "owner"
        condition = "r.owner_actor_id=:actor"
    async with db.begin():
        row = await one(
            db,
            f"""SELECT r.id FROM workbench_mcp_requests r WHERE
            r.id=:request AND r.revision=:revision AND {condition} FOR SHARE""",
            actor=who,
            request=request,
            revision=revision,
        )
        if not row:
            raise NotFoundError()
        await db.execute(
            text("""UPDATE workbench_mcp_notices n SET received_at=clock_timestamp()
            FROM workbench_mcp_events e WHERE n.event_id=e.id AND e.request_id=:request
            AND e.revision<=:revision AND n.audience=:audience AND n.received_at IS NULL"""),
            dict(request=request, revision=revision, audience=audience),
        )
