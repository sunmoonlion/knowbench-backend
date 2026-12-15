"""Platform Agent desk. Scope comes from the current appointment, never the draft."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import AwareDatetime
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.special_agent import Change, Cursor, Detail, Directory, Receipt
from app.application.errors.exceptions import AppException
from app.domain.security import Principal
from app.infrastructure.storage.postgres import get_db_session
from app.infrastructure.workbench import special_agents
from app.interfaces.http.middleware.auth import require_knowbench_admin

Staff = Annotated[Principal, Depends(require_knowbench_admin)]
DB = Annotated[AsyncSession, Depends(get_db_session)]


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/admin/v1/special-agents", dependencies=[Depends(private)])


@router.get("")
async def special_directory(
    staff: Staff,
    db: DB,
    assignment: UUID | None = None,
    at: AwareDatetime | None = None,
    after: UUID | None = None,
) -> Directory:
    if (at is None) != (after is None):
        raise AppException("invalid_cursor", 422)
    return await special_agents.directory(
        db, staff, assignment, Cursor(at=at, after=after) if at and after else None
    )


@router.get("/receipts/{operation_id}")
async def special_receipt(
    operation_id: UUID, assignment: UUID, staff: Staff, db: DB
) -> Receipt:
    return await special_agents.receipt(db, staff, assignment, operation_id)


@router.get("/{agent_id}")
async def special_detail(
    agent_id: UUID, assignment: UUID, staff: Staff, db: DB
) -> Detail:
    return await special_agents.detail(db, staff, assignment, agent_id)


@router.post("")
async def special_save(change: Change, staff: Staff, db: DB) -> Receipt:
    return await special_agents.save(db, staff, change)
