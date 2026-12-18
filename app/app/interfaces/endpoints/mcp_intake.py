"""The one KnowBench service-connection page submits and reads the user's requests."""

from functools import partial
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import AwareDatetime
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import mcp_intake as dto
from app.application.errors.exceptions import NotFoundError
from app.domain.security import Principal
from app.infrastructure.storage.postgres import get_db_session
from app.infrastructure.workbench import (
    mcp_deployments as deployment,
)
from app.infrastructure.workbench import (
    mcp_intake as intake,
)
from app.interfaces.endpoints.workbench_routes import require_workbench_enabled
from app.interfaces.http.middleware.auth import get_web_current_user
from core.config import get_settings


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


User = Annotated[Principal, Depends(get_web_current_user)]
DB = Annotated[AsyncSession, Depends(get_db_session)]
router = APIRouter(
    prefix="/workbench/method-skill-center/requests",
    dependencies=[Depends(require_workbench_enabled), Depends(private)],
)


@router.post("", status_code=201)
async def submit_service_request(
    user: User, db: DB, body: dto.Submission
) -> dto.Receipt:
    return await intake.submit(db, user, body)


@router.get("")
async def my_service_requests(
    user: User,
    db: DB,
    state: dto.State | None = None,
    q: Annotated[str, Query(max_length=110)] = "",
    request_id: UUID | None = None,
    before: AwareDatetime | None = None,
    after: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=40)] = 12,
) -> dto.PersonalPage:
    status = partial(
        deployment.availability,
        db,
        deployment.registry(get_settings()),
        intake.actor(user),
    )
    return await intake.personal(
        db,
        user,
        status,
        state=state,
        query=q,
        request=request_id,
        after=after,
        before=before,
        limit=limit,
    )


@router.get("/receipts/{operation}")
async def submission_receipt(operation: UUID, db: DB, user: User) -> dto.Receipt:
    record = await intake.receipt(db, intake.actor(user), operation, role="web")
    if not record or record.action != "submit":
        raise NotFoundError()
    return record


@router.post("/{request}/seen/{revision}", status_code=204)
async def read_service_notice(request: UUID, revision: int, user: User, db: DB):
    await intake.acknowledge(db, user, request, revision, admin=False)
