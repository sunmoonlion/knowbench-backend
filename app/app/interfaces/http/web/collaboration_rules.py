"""My collaboration settings. No model, partner or resource participates in these checks."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.collaboration_rules import Check, Proposal, Save, Settings
from app.domain.security import Principal
from app.infrastructure.storage.postgres import get_db_session
from app.infrastructure.workbench import collaboration_rules
from app.interfaces.endpoints.workbench_routes import require_workbench_enabled
from app.interfaces.http.middleware.auth import get_web_current_user


def private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(
    prefix="/workbench/collaboration-rules",
    dependencies=[Depends(require_workbench_enabled), Depends(private)],
)
Owner = Annotated[Principal, Depends(get_web_current_user)]
DB = Annotated[AsyncSession, Depends(get_db_session)]


@router.get("")
async def current_rules(user: Owner, db: DB) -> Settings:
    return await collaboration_rules.settings(db, user)


@router.get("/operations/{operation_id}")
async def original_rules(user: Owner, db: DB, operation_id: UUID) -> Settings:
    return await collaboration_rules.settings(db, user, operation_id)


@router.post("/check")
async def check_rules(user: Owner, db: DB, body: Proposal) -> Check:
    return await collaboration_rules.check(db, user, body)


@router.post("")
async def save_rules(user: Owner, db: DB, body: Save) -> Settings:
    return await collaboration_rules.save(db, user, body)
