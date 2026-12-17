"""KnowService lists and rechecks one signed-in person's workbench items."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.application.dto.center_pending import Location, Page
from app.infrastructure.repositories.center_pending import list_pending, locate_pending
from app.interfaces.http.internal.center_owner import Database, Owner
from app.interfaces.http.internal.host_guard import internal_host_only

router = APIRouter(
    prefix="/internal/v1/center/pending", dependencies=[Depends(internal_host_only)]
)


@router.get("")
async def pending(
    actor: Owner,
    session: Database,
    after: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=40)] = 10,
) -> Page:
    return await list_pending(session, actor, after, limit)


@router.get("/{item}")
async def locate(item: UUID, actor: Owner, session: Database) -> Location:
    return await locate_pending(session, actor, item)
