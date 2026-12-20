"""The admin dashboard reads requirements and records revision-bound decisions."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime

from app.application.dto import environment_review as dto
from app.application.errors.exceptions import AppException, NotFoundError
from app.application.workbench.environment_review import EnvironmentDesk
from app.domain.workbench.environment_review import REVIEWER
from app.infrastructure.external.relationship import independent
from app.infrastructure.workbench.environment_review import EnvironmentReviews
from app.interfaces.http.admin.review_sessions import (
    DB,
    SID,
    Login,
    ReviewerSessions,
    Staff,
    check_current,
    private,
)

router = APIRouter(
    prefix="/admin/v1/program-environments", dependencies=[Depends(private)]
)
reviewers = ReviewerSessions(REVIEWER)


def desk(db: DB, staff: Staff):
    return EnvironmentDesk(EnvironmentReviews(db), staff, independent)


Desk = Annotated[EnvironmentDesk, Depends(desk)]


@router.get("")
async def environment_desk(
    service: Desk,
    login: Login,
    sid: SID,
    queue: dto.Queue,
    q: Annotated[str, Query(max_length=170)] = "",
    since: AwareDatetime | None = None,
    until: AwareDatetime | None = None,
    after: UUID | None = None,
    stamp: AwareDatetime | None = None,
    limit: Annotated[int, Query(ge=1, le=30)] = 12,
) -> dto.Page:
    if (after is None) != (stamp is None):
        raise AppException("invalid_cursor")
    cursor = (
        dto.Cursor(request_id=after, submitted_at=stamp) if after and stamp else None
    )
    page = await service.page(
        queue=queue, search=q, cursor=cursor, since=since, until=until, limit=limit
    )
    await check_current(sid, service.staff, login)
    await reviewers.remember(service.staff, sid)
    return page


@router.get("/receipts/{operation}")
async def environment_receipt(
    operation: UUID, service: Desk, sid: SID, login: Login
) -> dto.Receipt:
    receipt = await service.receipt(operation)
    if not receipt:
        raise NotFoundError()
    await check_current(sid, service.staff, login)
    return receipt


@router.get("/{request}/reviewers")
async def environment_reviewers(
    request: UUID, service: Desk, sid: SID, login: Login
) -> list[dto.Candidate]:
    people = await service.candidates(request, reviewers)
    await check_current(sid, service.staff, login)
    return people


@router.post("/{request}/review")
async def environment_review(
    request: UUID, service: Desk, sid: SID, login: Login, body: dto.Review
) -> dto.Receipt:
    return await service.decide(
        request,
        body,
        peer=reviewers.peer,
        current=lambda: check_current(sid, service.staff, login),
    )


@router.post("/{request}/transfer")
async def environment_transfer(
    request: UUID, service: Desk, sid: SID, login: Login, body: dto.Transfer
) -> dto.Receipt:
    return await service.decide(
        request,
        body,
        peer=reviewers.peer,
        current=lambda: check_current(sid, service.staff, login),
    )
