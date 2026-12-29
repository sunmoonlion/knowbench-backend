"""Staff service requests. No connection credentials or access to personal tools."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime

from app.application.dto import mcp_intake as dto
from app.application.errors.exceptions import NotFoundError
from app.domain.workbench.capability_contract import AdminOperations
from app.domain.workbench.mcp_refresh import MAX_LISTING_TOOLS
from app.domain.workbench.mcp_reviews import Receipt as ReviewReceipt
from app.domain.workbench.mcp_reviews import ReviewRequest
from app.domain.workbench.operation_labels import Label, PublicCorrection
from app.infrastructure.external.relationship import independent
from app.infrastructure.workbench import mcp_decisions
from app.infrastructure.workbench import (
    mcp_deployments as deployment,
)
from app.infrastructure.workbench import (
    mcp_intake as intake,
)
from app.interfaces.http.admin.review_sessions import (
    DB,
    SID,
    Login,
    ReviewerSessions,
    Staff,
    check_current,
    private,
)
from core.config import get_settings

router = APIRouter(prefix="/admin/v1/mcp-requests", dependencies=[Depends(private)])
reviewers = ReviewerSessions(intake.REVIEW)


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
    await reviewers.remember(staff, sid)
    return page


@router.get("/{request}/reviewers")
async def intake_reviewers(request: UUID, staff: Staff, db: DB) -> list[dto.Reviewer]:
    row = await intake.assigned(db, staff, request)
    if "transfer" not in intake.available(row, staff.actor_id, staff.roles[0]):
        raise NotFoundError()
    return [
        dto.Reviewer.model_validate(candidate)
        for candidate in await reviewers.candidates(row, staff, independent)
    ]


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
        check_staff=lambda: check_current(sid, staff, login),
        peer=reviewers.peer,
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
        check_staff=lambda: check_current(sid, staff, login),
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
    response_model=AdminOperations,
    response_model_exclude_unset=True,
)
async def reviewed_operations(
    service_id: UUID,
    staff: Staff,
    db: DB,
    revision: int = Query(ge=1),
    q: str = Query("", max_length=110),
    offset: int = Query(0, ge=0, le=MAX_LISTING_TOOLS),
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
        check_staff=lambda: check_current(sid, staff, login),
    )


@router.post("/registry/{service_id}/operations/reviews")
async def decide_operation_modes(
    service_id: UUID, body: ReviewRequest, db: DB, staff: Staff, sid: SID, login: Login
) -> ReviewReceipt:
    """Integration desk confirms mode changes on the ten visible public rows at most."""
    return await mcp_decisions.decide(
        db,
        staff,
        get_settings(),
        service_id,
        body,
        check_staff=lambda: check_current(sid, staff, login),
    )


@router.get("/operation-receipts/{operation}")
async def mcp_review_receipt(operation: UUID, db: DB, staff: Staff) -> ReviewReceipt:
    """Recover the reviewer's original decision without applying it again."""
    record = await mcp_decisions.receipt(db, staff, operation)
    if not record:
        raise NotFoundError()
    return record


@router.get("/operation-receipts")
async def recent_mcp_review_receipts(db: DB, staff: Staff) -> list[ReviewReceipt]:
    """Recover the operator's last ten decisions from another browser."""
    return await mcp_decisions.recent(db, staff)
