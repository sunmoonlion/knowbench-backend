"""The service delivery worker registers one referral, then reads only its public events."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.service_handoff import (
    EvidenceReply,
    Receipt,
    Referral,
    ScopedRequest,
)
from app.infrastructure.security.relation_auth import require_service_handoff
from app.infrastructure.storage.postgres import get_db_session
from app.infrastructure.workbench.service_handoffs import read, receive, respond, stop
from app.interfaces.http.internal.host_guard import internal_host_only


def private(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/internal/v1/knowbot-runtime/service-handoffs",
    dependencies=[
        Depends(internal_host_only),
        Depends(require_service_handoff),
        Depends(private),
    ],
)
Database = Annotated[AsyncSession, Depends(get_db_session)]


@router.post("")
async def handoff(db: Database, body: Referral) -> Receipt:
    async with db.begin():
        return await receive(db, body)


@router.post("/evidence")
async def submit_evidence(db: Database, body: EvidenceReply) -> Receipt:
    async with db.begin():
        return await respond(db, body)


@router.post("/withdrawals")
async def withdraw_handoff(db: Database, body: ScopedRequest) -> Receipt:
    async with db.begin():
        return await stop(db, body)


@router.get("/{work}/{revision}")
async def check_handoff(
    db: Database,
    work: UUID,
    revision: Annotated[int, Path(ge=1, le=2**53 - 1)],
    after: Annotated[int, Query(ge=0, le=2**53 - 1)] = 0,
) -> Receipt:
    async with db.begin():
        return await read(db, work, revision, after)
