"""Reconcile operator decisions against the registry loaded in this environment."""

from uuid import UUID, uuid4

from sqlalchemy import text

from app.application.dto import mcp_intake as dto
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.security.staff_policy import VERSION
from app.domain.workbench.capabilities import digest
from app.infrastructure.workbench.mcp_intake import OPS, actor, independent, one
from core.config import get_settings


def registry(settings):
    return {
        s.service_id: s
        for s in settings.workbench_mcp_services
        if s.environment == settings.env and s.audience != "supply"
    }


def state(spec, record):
    if not record or record.revision < spec.revision:
        return "pending"
    if record.revision != spec.revision or record.config_digest != spec.fingerprint:
        return "unknown"
    return record.status


async def latest(db, spec, *, lock=False):
    return await one(
        db,
        f"""SELECT * FROM workbench_mcp_deployments
        WHERE service_id=:id AND environment=:env ORDER BY revision DESC LIMIT 1
        {"FOR UPDATE" if lock else ""}""",
        id=spec.service_id,
        env=spec.environment,
    )


async def availability(db, directory, owner, service_id):
    if not service_id:
        return "pending"
    spec = directory.get(service_id)
    if not spec:
        return "unknown"
    status = state(spec, await latest(db, spec))
    if status in ("stopped", "unknown"):
        return status
    if status == "ready" and spec.permits(owner):
        return "connectable"
    return "pending"


async def choices(db, directory):
    if not directory:
        return []
    rows = (
        await db.execute(
            text("""SELECT DISTINCT ON (d.service_id) d.*, x.status public_status,x.count public_count
          FROM workbench_mcp_deployments d
          LEFT JOIN workbench_mcp_discoveries x ON x.id=d.attempt AND x.scope='public'
            AND x.service_id=d.service_id AND x.environment=d.environment
            AND x.revision=d.revision AND x.config_digest=d.config_digest
          WHERE d.environment=:env ORDER BY d.service_id,d.revision DESC"""),
            dict(env=next(iter(directory.values())).environment),
        )
    ).mappings()
    indexed = {r.service_id: r for r in rows}
    items = []
    for spec in sorted(
        directory.values(), key=lambda s: (s.name, s.provider, str(s.service_id))
    ):
        row = indexed.get(spec.service_id)
        status = state(spec, row)
        current = row if row and row.revision == spec.revision else None
        items.append(
            dto.ServiceChoice(
                service_id=spec.service_id,
                name=spec.name,
                revision=spec.revision,
                provider=spec.provider,
                purpose=spec.purpose,
                environment=spec.environment,
                audience=spec.audience,
                endpoint=spec.url,
                authentication=list(spec.authentication),
                basis=spec.fingerprint,
                status=status,
                attempt=current.attempt if current else None,
                fault=current.fault if current else None,
                checked_at=current.checked_at if current else None,
                public_status=current.public_status if current else None,
                public_count=current.public_count
                if current and current.public_status == "complete"
                else None,
            )
        )
    return items


async def receipt(db, who, operation, *, proof=None):
    row = await one(
        db,
        """SELECT service_id,revision,attempt,action,request_digest FROM workbench_mcp_deployment_events
        WHERE actor_id=:who AND operation_id=:op""",
        who=who,
        op=operation,
    )
    if not row:
        return None
    if proof and proof != row.request_digest:
        raise AppException("operation_mismatch", 409)
    return dto.DeploymentReceipt(
        service_id=row.service_id,
        revision=row.revision,
        operation_id=operation,
        attempt=row.attempt,
        action=row.action,
    )


async def change(
    db, staff, request: UUID, body: dto.Deployment, *, settings, check_staff
):
    who = actor(staff, admin=True)
    if staff.roles != (OPS,):
        raise ForbiddenError()
    proof = digest([str(request), body.model_dump(mode="json")])
    async with db.begin():
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k,118))"),
            dict(k=str(who) + "/" + str(body.operation_id)),
        )
        old = await receipt(db, who, body.operation_id, proof=proof)
        if old:
            return old
        spec = registry(settings).get(body.service_id)
        if not spec:
            raise NotFoundError()
        if spec.revision != body.revision or spec.fingerprint != body.basis:
            raise AppException("registration_changed", 409)
        row = await one(
            db,
            """SELECT r.*,u.issuer,u.organization,u.subject FROM workbench_mcp_requests r
            JOIN auth_user u ON u.id=r.owner_actor_id AND u.active AND u.surface='web'
            WHERE r.id=:id AND r.state='accepted' AND r.service_id=:service AND r.owner_actor_id<>:who FOR UPDATE OF r""",
            id=request,
            service=body.service_id,
            who=who,
        )
        if not row:
            raise NotFoundError()
        if row.revision != body.request_revision:
            raise AppException("request_changed", 409)
        check = await independent(row, staff, "disposition")
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k,119))"),
            dict(k=str(spec.service_id)),
        )
        current = await latest(db, spec, lock=True)
        status = state(spec, current)
        await check_staff()
        key = dict(
            service=spec.service_id,
            env=spec.environment,
            rev=spec.revision,
            basis=spec.fingerprint,
            who=who,
            request=request,
            proof=proof,
            policy=VERSION,
            op=body.operation_id,
            action=body.action,
            check=check,
        )
        if (
            body.action == "check"
            and status == "pending"
            and body.previous_attempt is None
        ):
            attempt = uuid4()
            await db.execute(
                text("""INSERT INTO workbench_mcp_deployments
                (service_id,environment,revision,config_digest,status,actor_id,request_id,attempt)
                VALUES (:service,:env,:rev,:basis,'checking',:who,:request,:attempt)"""),
                {**key, "attempt": attempt},
            )
        elif status in ("pending", "unknown") or not current:
            raise AppException("registration_changed", 409)
        elif body.action == "check":
            # Concurrent checks for the same configuration share the first job.
            if status not in ("checking", "ready"):
                raise AppException("check_current_attempt", 409)
            attempt = current.attempt
        elif not body.previous_attempt or current.attempt != body.previous_attempt:
            raise AppException("check_current_attempt", 409)
        else:
            attempt = current.attempt
            if body.action == "stop" and status != "stopped":
                await db.execute(
                    text("""UPDATE workbench_mcp_deployments SET status='stopped',checked_at=now()
                   WHERE service_id=:service AND environment=:env AND revision=:rev"""),
                    key,
                )
            elif body.action == "retry" and status == "failed":
                attempt = uuid4()
                await db.execute(
                    text("""UPDATE workbench_mcp_deployments SET status='checking',
                    started_at=now(),checked_at=NULL,fault=NULL,attempt=:attempt,actor_id=:who,request_id=:request
                    WHERE service_id=:service AND environment=:env AND revision=:rev"""),
                    {**key, "attempt": attempt},
                )
            elif body.action != "verify":
                raise AppException("check_current_attempt", 409)
        await db.execute(
            text("""INSERT INTO workbench_mcp_deployment_events
              (operation_id,actor_id,service_id,environment,revision,attempt,request_digest,policy,action,check_id,request_id)
              VALUES (:op,:who,:service,:env,:rev,:attempt,:proof,:policy,:action,:check,:request)"""),
            {**key, "attempt": attempt},
        )
    return dto.DeploymentReceipt(
        service_id=spec.service_id,
        revision=spec.revision,
        operation_id=body.operation_id,
        attempt=attempt,
        action=body.action,
    )


async def stage_page(db, spec, attempt, number, batch, cursor):
    from app.domain.workbench.capabilities import CapabilityError
    from app.domain.workbench.tool_registry import ToolRegistration

    async with db.begin():
        run = await one(
            db,
            """SELECT status FROM workbench_mcp_discoveries WHERE id=:id FOR UPDATE""",
            id=attempt,
        )
        if not run or run.status != "fetching":
            raise CapabilityError("This listing has already closed")
        await db.execute(
            text("""INSERT INTO workbench_mcp_pages(discovery_id,page_number,cursor_digest,item_count)
          VALUES(:attempt,:page,:cursor,:count)"""),
            dict(
                attempt=attempt,
                page=number,
                cursor=digest(cursor) if cursor else None,
                count=len(batch),
            ),
        )
        if batch:
            definitions = [
                ToolRegistration.discover("mcp", spec.url, item) for item in batch
            ]
            await db.execute(
                text("""INSERT INTO workbench_mcp_definitions
              (discovery_id,page_number,native_name,descriptor_digest,descriptor)
              VALUES (:run,:page,:name,:digest,cast(:descriptor as jsonb))"""),
                [
                    dict(
                        run=attempt,
                        page=number,
                        name=d.name,
                        digest=d.descriptor_digest,
                        descriptor=d.descriptor_json,
                    )
                    for d in definitions
                ],
            )


async def verify(db, settings, ack):
    """At most one caller starts a given attempt, even across concurrent applications."""
    from functools import partial

    from app.domain.workbench.capabilities import (
        CapabilityError,
        CapabilityReauthRequired,
    )
    from app.infrastructure.workbench.capability_mcp import RemoteMcp

    spec = registry(settings).get(ack.service_id)
    if not spec or ack.revision != spec.revision:
        return
    async with db.begin():
        job = await latest(db, spec, lock=True)
        if not job or job.attempt != ack.attempt or state(spec, job) != "checking":
            return
        if ack.action == "verify":
            await db.execute(
                text("""WITH expired AS (
                UPDATE workbench_mcp_deployments SET status='unknown',fault='missing_receipt',checked_at=now()
                WHERE attempt=:id AND status='checking' AND started_at<now()-interval '2 minutes'
                RETURNING attempt)
              UPDATE workbench_mcp_discoveries SET status='unknown',finished_at=now()
              WHERE id IN (SELECT attempt FROM expired) AND status='fetching'"""),
                dict(id=ack.attempt),
            )
            return
        opened = await one(
            db,
            """INSERT INTO workbench_mcp_discoveries
          (id,service_id,environment,revision,config_digest,scope,status)
          VALUES (:id,:service,:env,:rev,:basis,'public','fetching') ON CONFLICT DO NOTHING RETURNING id""",
            id=ack.attempt,
            service=ack.service_id,
            env=spec.environment,
            rev=spec.revision,
            basis=spec.fingerprint,
        )
        if not opened:
            return
    content = None
    count = None
    try:
        tools = await RemoteMcp((spec.url,)).discover(
            spec.url, None, record_page=partial(stage_page, db, spec, ack.attempt)
        )
        content = digest(sorted(tools, key=lambda t: t["name"]))
        count = len(tools)
        result = "complete"
    except CapabilityReauthRequired:
        result = "login"
    except CapabilityError:
        result = "incomplete"
    async with db.begin():
        job = await latest(db, spec, lock=True)
        if not job or job.attempt != ack.attempt or state(spec, job) != "checking":
            result = "stale"
            count = content = None
        updated = await one(
            db,
            """UPDATE workbench_mcp_discoveries SET status=:result,finished_at=clock_timestamp(),
            count=:count,content_digest=:content WHERE id=:id AND status='fetching' RETURNING id""",
            id=ack.attempt,
            result=result,
            count=count,
            content=content,
        )
        if updated and result != "stale":
            await db.execute(
                text("""UPDATE workbench_mcp_deployments SET
                status=:status,checked_at=clock_timestamp(),fault=:fault WHERE attempt=:id AND status='checking'"""),
                dict(
                    status="ready" if result in ("complete", "login") else "failed",
                    fault="listing_incomplete" if result == "incomplete" else None,
                    id=ack.attempt,
                ),
            )


async def personal_services(db, owner, *, lock=False):
    """Validate deployment, environment and audience together in this transaction."""
    directory = registry(get_settings())
    candidates = {k: s for k, s in directory.items() if s.permits(owner)}
    if not candidates:
        return {}
    # Lock rows in service order for a final check before publishing a new credential.
    rows = (
        (
            await db.execute(
                text(f"""SELECT d.* FROM workbench_mcp_deployments d
        WHERE d.service_id=ANY(CAST(:ids AS uuid[])) AND d.environment=:environment
        AND d.revision=(SELECT max(r.revision) FROM workbench_mcp_deployments r
          WHERE r.service_id=d.service_id AND r.environment=d.environment)
        ORDER BY d.service_id {"FOR SHARE OF d" if lock else ""}"""),
                dict(
                    ids=list(candidates),
                    environment=next(iter(candidates.values())).environment,
                ),
            )
        )
        .mappings()
        .all()
    )
    return {
        r.service_id: candidates[r.service_id]
        for r in rows
        if state(candidates[r.service_id], r) == "ready"
    }
