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
from app.infrastructure.external.relationship import independent
from app.infrastructure.workbench import mcp_rules
from app.infrastructure.workbench.mcp_discovery import stage_page, staged_operations
from app.infrastructure.workbench.mcp_intake import OPS, REVIEW, actor, one
from core.config import get_settings


def registry(settings):
    return {
        s.service_id: s
        for s in settings.workbench_mcp_services
        if s.environment == settings.env and s.audience != "supply"
    }


def _matches(spec, record):
    return (
        record is not None
        and record.revision == spec.revision
        and record.config_digest == spec.fingerprint
    )


def state(spec, record):
    if not record or record.revision < spec.revision:
        return "pending"
    if not _matches(spec, record):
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


async def choices(db, settings):
    directory = registry(settings)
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
        # A changed registration cannot inherit the prior attempt or public
        # discovery, even when its author reused the revision number.
        current = row if _matches(spec, row) else None
        conflict = status == "unknown" and current is None
        items.append(
            dto.ServiceChoice(
                lookup_operations=[
                    (dto.LocalReview if op.local else dto.BrowserReview).model_validate(
                        {
                            **op.lookup.preview(),
                            "operation": op.operation,
                            "revision": op.version,
                            "policy_digest": op.policy_digest,
                        }
                    )
                    for op in await mcp_rules.interactive_policies(db, spec)
                    if op.lookup
                ]
                if spec.locations
                else [],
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
                fault="registration_changed"
                if conflict
                else current.fault
                if current
                else None,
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


async def record_public_page(db, spec, attempt, number, batch, cursor):
    async with db.begin():
        await stage_page(db, spec, attempt, number, batch, cursor)


async def verify(db, settings, ack):
    """At most one caller starts a given attempt, even across concurrent applications."""
    from functools import partial

    from app.domain.workbench.capabilities import (
        CapabilityError,
        CapabilityReauthRequired,
    )
    from app.domain.workbench.mcp_refresh import fingerprint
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
        save = partial(record_public_page, db, spec, ack.attempt)
        if spec.locations:
            from app.application.workbench.browser_lookup import discover
            from app.infrastructure.workbench.browser_executor import configured_browser

            async with db.begin():
                ops = await mcp_rules.interactive_policies(db, spec)
            # Public review can publish local requirements, never inspect or
            # impersonate a user's device. Connection setup checks that device.
            cloud = [op for op in ops if op.browser]
            tools = (
                await discover(configured_browser(settings), cloud, job.actor_id)
                if cloud
                else []
            )
            tools.extend(op.local.descriptor(op.tool_name) for op in ops if op.local)
            if not tools:
                raise CapabilityError("No reviewed interactive operation")
            await save(1, tools, None)
        else:
            tools = await RemoteMcp((spec.url,)).discover(
                spec.url, None, record_page=save
            )
        content = fingerprint(tools)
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
        elif result == "complete":
            staged = await staged_operations(db, ack.attempt)
            if staged is None or fingerprint(staged) != content:
                result = "incomplete"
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


async def personal_services(
    db, owner, *, lock=False, installed_only=False, service_id=None
):
    """Validate deployment, environment and audience together in this transaction."""
    directory = registry(get_settings())
    candidates = {
        k: s
        for k, s in directory.items()
        if (service_id is None or k == service_id) and s.permits(owner)
    }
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
        AND (NOT :installed OR EXISTS (SELECT FROM workbench_capability_assets a
               WHERE a.owner_actor_id=:owner AND a.kind='connection' AND a.catalog_entry IS NOT NULL
                 AND a.catalog_entry->>'service'=d.service_id::text))
        ORDER BY d.service_id {"FOR SHARE OF d" if lock else ""}"""),
                dict(
                    ids=list(candidates),
                    installed=installed_only,
                    owner=owner,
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


async def reviewed_operations(
    db,
    staff,
    settings,
    service_id,
    *,
    revision,
    q="",
    offset=0,
    body=None,
    check_staff=None,
):
    """Integration reviewers maintain public definitions independently of intake decisions."""
    from app.application.workbench.public_operations import complete_public, page
    from app.domain.workbench.errors import WorkbenchError
    from app.infrastructure.workbench.repository import WorkbenchRepository

    who = actor(staff, admin=True)
    if staff.roles != (REVIEW,):
        raise ForbiddenError()
    spec = registry(settings).get(service_id)
    if not spec:
        raise NotFoundError()
    repo = WorkbenchRepository(db)
    try:
        async with repo.transaction(independent=True):
            if not body:
                if state(spec, await latest(db, spec)) != "ready":
                    raise NotFoundError()
                entries = await mcp_rules.rules(db, [spec])
                repo.default_catalog.replace(
                    await mcp_rules.admitted(db, {service_id: spec}, rows=entries)
                )
                result = await page(
                    repo, repo.default_catalog, spec, revision, None, q, offset
                )
                index = {entry.native_name: entry for entry in entries}
                attempt = (await latest(db, spec)).attempt
                for item in result["items"]:
                    row = index.get(item["name"])
                    item["proposal"] = (
                        mcp_rules.option(row, spec, item["descriptor_digest"], attempt)
                        if row
                        else None
                    )
                return result
            if state(spec, await latest(db, spec, lock=True)) != "ready":
                raise NotFoundError()
            _, tools = await complete_public(repo, spec, revision, body.basis)
            if not any(
                tool["name"] == body.name and digest(tool) == body.descriptor_digest
                for tool in tools
            ):
                raise NotFoundError()
            if not check_staff or await check_staff() != staff:
                raise ForbiddenError()
            proof = digest(["reviewer", spec.fingerprint, body.model_dump(mode="json")])
            return await repo.save_wording(spec, None, who, body, "reviewer", proof)
    except WorkbenchError as exc:
        raise AppException(code=exc.code, status_code=exc.http_status) from exc
