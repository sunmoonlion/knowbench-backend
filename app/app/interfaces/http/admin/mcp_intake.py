"""Staff service requests. No connection credentials or access to personal tools."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Query, Response
from pydantic import AwareDatetime
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import mcp_intake as dto
from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.domain.security import BrowserSession, Principal
from app.domain.workbench.capability_contract import PublicOperations
from app.domain.workbench.operation_labels import Label, PublicCorrection
from app.infrastructure.security.staff import selected_staff
from app.infrastructure.storage.postgres import get_db_session
from app.infrastructure.storage.redis import get_redis
from app.infrastructure.workbench import (
    mcp_deployments as deployment,
)
from app.infrastructure.workbench import (
    mcp_intake as intake,
)
from app.interfaces.http.middleware.auth import (
    admin_auth_service,
    get_admin_browser_session,
    live_staff,
    require_knowbench_admin,
)
from core.config import get_settings

profile = get_settings().browser_profile("admin")
Staff = Annotated[Principal, Depends(require_knowbench_admin)]
Login = Annotated[BrowserSession, Depends(get_admin_browser_session)]
SID = Annotated[str, Cookie(alias=profile.session_cookie_name)]
DB = Annotated[AsyncSession, Depends(get_db_session)]
PRESENCE = get_settings().app_slug + ":integration-presence:"


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/admin/v1/mcp-requests", dependencies=[Depends(private)])


async def _current(sid, owner, login=None):
    raw = await admin_auth_service.get_browser_session(sid)
    if not owner or not raw or raw.principal.actor_id != owner:
        raise ForbiddenError()
    roles = await live_staff(
        raw, get_settings(), authority=admin_auth_service, session_id=sid
    )
    active = selected_staff(raw, roles)
    if login and login != active:
        raise ForbiddenError(code="assignment_changed")
    if not login and active.principal.roles != (intake.REVIEW,):
        raise ForbiddenError(code="target_unavailable")
    return active.principal


async def _peer(who):
    sid = await get_redis().client.get(PRESENCE + str(who))
    if not sid:
        raise ForbiddenError(code="target_unavailable")
    return await _current(sid, who)


@router.get("")
async def intake_desk(
    staff: Staff,
    db: DB,
    sid: SID,
    queue: dto.Queue,
    q: Annotated[str, Query(max_length=110)] = "",
    after: UUID | None = None,
    before: AwareDatetime | None = None,
    limit: Annotated[int, Query(ge=1, le=40)] = 12,
) -> dto.Desk:
    page = await intake.desk(
        db, staff, queue=queue, query=q, after=after, before=before, limit=limit
    )
    if staff.roles == (intake.REVIEW,):
        await get_redis().client.set(PRESENCE + str(staff.actor_id), sid, ex=120)
    return page


@router.get("/{request}/reviewers")
async def intake_reviewers(request: UUID, staff: Staff, db: DB) -> list[dto.Reviewer]:
    row = await intake.assigned(db, staff, request)
    if "transfer" not in intake.available(row, staff.actor_id, staff.roles[0]):
        raise NotFoundError()
    items = {}
    async for key in get_redis().client.scan_iter(match=PRESENCE + "*", count=50):
        who = UUID(key.removeprefix(PRESENCE))
        if who in (row.owner_actor_id, staff.actor_id, row.reviewer) or who in items:
            continue
        try:
            candidate = await _peer(who)
            await intake.independent(row, candidate, "receive")
        except ForbiddenError:
            continue
        items[who] = dto.Reviewer(
            actor_id=who, name=candidate.display_name or str(who)[:8]
        )
    return sorted(items.values(), key=lambda x: (x.name, x.actor_id))


@router.post("/{request}/review")
async def intake_review(
    request: UUID, staff: Staff, db: DB, sid: SID, login: Login, body: dto.Review
) -> dto.Receipt:
    return await intake.review(
        db,
        staff,
        request,
        body,
        service_by_id=deployment.registry(get_settings()).get,
        check_staff=lambda: _current(sid, staff.actor_id, login),
        peer=_peer,
    )


@router.get("/receipts/{operation}")
async def intake_receipt(operation: UUID, db: DB, staff: Staff) -> dto.Receipt:
    record = await intake.receipt(
        db, intake.actor(staff, admin=True), operation, role=staff.roles[0]
    )
    if not record or record.action == "submit":
        raise NotFoundError()
    return record


@router.post("/{request}/seen/{revision}", status_code=204)
async def intake_seen(request: UUID, revision: int, db: DB, staff: Staff):
    await intake.acknowledge(db, staff, request, revision, admin=True)


@router.get("/registry")
async def intake_registry(db: DB, staff: Staff) -> list[dto.ServiceChoice]:
    return await deployment.choices(db, get_settings())


@router.post("/{request}/deployments")
async def intake_deploy(
    request: UUID, body: dto.Deployment, db: DB, staff: Staff, sid: SID, login: Login
) -> dto.DeploymentReceipt:
    settings = get_settings()
    saved = await deployment.change(
        db,
        staff,
        request,
        body,
        settings=settings,
        check_staff=lambda: _current(sid, staff.actor_id, login),
    )
    if saved.action != "stop":
        await deployment.verify(db, settings, saved)
    return saved


@router.get("/deployment-receipts/{operation}")
async def intake_deployment_receipt(
    operation: UUID, db: DB, staff: Staff
) -> dto.DeploymentReceipt:
    record = await deployment.receipt(db, intake.actor(staff, admin=True), operation)
    if not record:
        raise NotFoundError()
    return record


@router.get(
    "/registry/{service_id}/operations",
    response_model=PublicOperations,
    response_model_exclude_unset=True,
)
async def reviewed_operations(
    service_id: UUID,
    staff: Staff,
    db: DB,
    revision: int = Query(ge=1),
    q: str = Query("", max_length=110),
    offset: int = Query(0, ge=0, le=100),
):
    """The integration desk searches a deployed service's anonymous list."""
    return await deployment.reviewed_operations(
        db, staff, get_settings(), service_id, revision=revision, q=q, offset=offset
    )


@router.post("/registry/{service_id}/operations/labels", response_model=Label)
async def amend_public_operation(
    service_id: UUID,
    body: PublicCorrection,
    staff: Staff,
    db: DB,
    sid: SID,
    login: Login,
):
    """Save display text from one public row after comparing its native wording."""
    return await deployment.reviewed_operations(
        db,
        staff,
        get_settings(),
        service_id,
        revision=body.revision,
        body=body,
        check_staff=lambda: _current(sid, staff.actor_id, login),
    )
