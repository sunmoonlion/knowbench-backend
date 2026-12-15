"""My agents in the Workbench sidebar. No registration is executable."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import AwareDatetime
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.personal_agent import (
    Action,
    Change,
    Directory,
    PageCursor,
    PersonalAgent,
    Receipt,
    State,
)
from app.application.errors.exceptions import BadRequestError
from app.domain.security import Principal
from app.infrastructure.storage.postgres import get_db_session
from app.infrastructure.workbench import personal_agents
from app.interfaces.endpoints.workbench_routes import require_workbench_enabled
from app.interfaces.http.middleware.auth import get_web_current_user


def private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(
    prefix="/workbench/personal-agents",
    dependencies=[Depends(require_workbench_enabled), Depends(private)],
)
DB = Annotated[AsyncSession, Depends(get_db_session)]
Owner = Annotated[Principal, Depends(get_web_current_user)]


@router.get("")
async def directory(
    user: Owner,
    db: DB,
    q: Annotated[str, Query(max_length=100)] = "",
    state: State | None = None,
    at: AwareDatetime | None = None,
    after: UUID | None = None,
) -> Directory:
    """List this owner's registrations under the current search and status filters."""
    if (at is None) != (after is None) or "\x00" in q:
        raise BadRequestError()
    page = PageCursor(at=at, after=after) if at and after else None
    return await personal_agents.directory(db, user, q, state, page)


@router.get("/{agent_id}")
async def detail(user: Owner, db: DB, agent_id: UUID) -> PersonalAgent:
    """Recheck the current revision, owner and allowed operations when managing an identity."""
    return await personal_agents.detail(db, user, agent_id)


@router.post("")
async def save(user: Owner, db: DB, body: Change) -> Receipt:
    """Apply the owner's confirmed registration, profile or lifecycle change."""
    return await personal_agents.change(db, user, body)


@router.get("/operations/{action}/{operation_id}")
async def find_receipt(
    user: Owner, db: DB, action: Action, operation_id: UUID
) -> Receipt:
    """Recover an uncertain save by its original id without reissuing it."""
    return await personal_agents.receipt(db, user, action, operation_id)
