"""Independent integration review of an exact anonymous listing. No account inspection."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.application.workbench.public_operations import complete_public
from app.domain.security import Principal
from app.domain.security.staff_policy import VERSION
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.mcp_reviews import Receipt, ReviewRequest
from app.domain.workbench.mcp_services import McpService
from app.infrastructure.external.relationship import independent
from app.infrastructure.workbench.mcp_deployments import latest, registry, state
from app.infrastructure.workbench.mcp_intake import REVIEW, actor, one
from app.infrastructure.workbench.mcp_rules import lock_service, option, rules
from app.infrastructure.workbench.repository import WorkbenchRepository


def reviewer(staff):
    who = actor(staff, admin=True)
    if staff.roles != (REVIEW,):
        raise ForbiddenError()
    return who


async def receipt(db, staff, operation, *, proof=None):
    row = await one(
        db,
        """SELECT c.*,x.revision FROM workbench_mcp_review_receipts c
        JOIN workbench_mcp_discoveries x ON x.id=c.attempt
        WHERE c.actor_id=:actor AND c.operation_id=:op""",
        actor=reviewer(staff),
        op=operation,
    )
    if not row:
        return None
    if proof and proof != row.request_digest:
        raise AppException("operation_mismatch", 409)
    entries = (
        await db.execute(
            text("""SELECT r.native_name AS name,r.rule_digest,d.agent,d.direct
        FROM workbench_mcp_operation_decisions d JOIN workbench_mcp_operation_rules r ON r.id=d.rule_id
        WHERE d.receipt_id=:receipt ORDER BY r.native_name"""),
            dict(receipt=row.id),
        )
    ).mappings()
    return Receipt(
        operation_id=operation,
        service_id=row.service_id,
        revision=row.revision,
        basis=row.listing_digest,
        items=tuple(entries),
        decided_at=row.decided_at,
    )


async def recent(db, staff):
    """A second browser can recover receipts even after a deployment is stopped."""
    rows = (
        await db.execute(
            text("""WITH recent AS (
        SELECT * FROM workbench_mcp_review_receipts WHERE actor_id=:actor ORDER BY id DESC LIMIT 10
    )
    SELECT c.operation_id,c.service_id,x.revision,c.listing_digest AS basis,c.decided_at,
        jsonb_agg(jsonb_build_object('name',r.native_name,'rule_digest',r.rule_digest,
            'agent',i.agent,'direct',i.direct) ORDER BY r.native_name) AS items
    FROM recent c JOIN workbench_mcp_discoveries x ON x.id=c.attempt
    JOIN workbench_mcp_operation_decisions i ON i.receipt_id=c.id
    JOIN workbench_mcp_operation_rules r ON r.id=i.rule_id
    GROUP BY c.id,c.operation_id,c.service_id,x.revision,c.listing_digest,c.decided_at
    ORDER BY c.id DESC"""),
            dict(actor=reviewer(staff)),
        )
    ).mappings()
    return [Receipt.model_validate(row) for row in rows]


async def check_public_decision(
    db: AsyncSession,
    staff: Principal,
    spec: McpService,
    revision: int,
    basis: str | None,
) -> tuple[UUID, dict[str, str], UUID]:
    """Lock the deployment and verify both the public list and reviewer independence."""
    who = reviewer(staff)
    await lock_service(db, spec)
    deployment = await latest(db, spec, lock=True)
    if state(spec, deployment) != "ready" or deployment.actor_id == who:
        raise ForbiddenError()
    request = await one(
        db,
        """SELECT r.id,r.revision,u.issuer,u.organization,u.subject
        FROM workbench_mcp_requests r JOIN auth_user u ON u.id=r.owner_actor_id
        WHERE r.id=:id AND r.state='accepted' AND r.service_id=:sid AND r.owner_actor_id<>:who
          AND u.surface='web'""",
        id=deployment.request_id,
        sid=spec.service_id,
        who=who,
    )
    if not request:
        raise NotFoundError()
    try:
        listing, tools = await complete_public(
            WorkbenchRepository(db), spec, revision, basis
        )
    except WorkbenchError as exc:
        raise AppException(exc.code, exc.http_status) from exc
    if listing["id"] != deployment.attempt:
        raise AppException("registration_changed", 409)
    conflict = await independent(request, staff, "disposition")
    return deployment.attempt, {tool["name"]: digest(tool) for tool in tools}, conflict


async def decide(db, staff, settings, service_id, body: ReviewRequest, check_staff):
    who = reviewer(staff)
    proof = digest([str(service_id), body.model_dump(mode="json")])
    async with db.begin():
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k,118))"),
            dict(k=str(who) + "/" + str(body.operation_id)),
        )
        previous = await receipt(db, staff, body.operation_id, proof=proof)
        if previous:
            return previous
        spec = registry(settings).get(service_id)
        if not spec:
            raise NotFoundError()
        attempt, public, conflict = await check_public_decision(
            db, staff, spec, body.revision, body.basis
        )
        if await check_staff() != staff:
            raise ForbiddenError()
        current = {row.rule_digest: row for row in await rules(db, [spec])}
        items = []
        for item in body.items:
            row = current.get(item.rule_digest)
            if not row:
                raise AppException("registration_changed", 409)
            review = option(row, spec, public.get(row.native_name), attempt)
            if (
                not review
                or review.previous != item.previous
                or (review.enabled.agent, review.enabled.direct)
                == (item.agent, item.direct)
            ):
                raise AppException("registration_changed", 409)
            if (
                (review.expired and (item.agent or item.direct))
                or (item.agent and not review.supported.agent)
                or (item.direct and not review.supported.direct)
            ):
                raise ForbiddenError()
            items.append(dict(rule=row.id, agent=item.agent, direct=item.direct))
        saved = await one(
            db,
            """INSERT INTO workbench_mcp_review_receipts
          (actor_id,operation_id,service_id,attempt,request_digest,listing_digest,independence_check,staff_policy)
          VALUES (:who,:op,:sid,:attempt,:proof,:basis,:check,:policy) RETURNING id""",
            who=who,
            op=body.operation_id,
            sid=service_id,
            attempt=attempt,
            proof=proof,
            basis=body.basis,
            check=conflict,
            policy=VERSION,
        )
        if not saved:
            raise AppException("review_receipt_unavailable", 503)
        await db.execute(
            text("""INSERT INTO workbench_mcp_operation_decisions
          (rule_id,receipt_id,agent,direct) VALUES (:rule,:receipt,:agent,:direct)"""),
            [{**item, "receipt": saved.id} for item in items],
        )
        result = await receipt(db, staff, body.operation_id, proof=proof)
        if not result or len(result.items) != len(items):
            raise AppException("review_receipt_unavailable", 503)
        return result
