"""The destination always rechecks the exchanged identity with KnowBase."""

from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.workbench.reading_drafts import Preparation, ReadingDraft, prepare
from app.bootstrap.workbench import knowbase_v2, web_workbench_store
from app.domain.security import Principal
from app.domain.workbench.errors import NotFound, WorkbenchError
from app.infrastructure.external.knowbase_client import KnowbaseRefused
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.workbench_routes import (
    _actor,
    _http,
    require_workbench_enabled,
)
from app.interfaces.http.middleware.auth import (
    get_web_current_user,
    get_web_knowbase_token_provider,
)

router = APIRouter(
    prefix="/workbench/reading-references",
    dependencies=[Depends(require_workbench_enabled)],
    tags=["Workbench"],
)


async def context(
    response: Response,
    reference: UUID,
    principal: Annotated[Principal, Depends(get_web_current_user)],
    token: Annotated[
        Callable[[], Awaitable[str]], Depends(get_web_knowbase_token_provider)
    ],
    session: Annotated[AsyncSession, Depends(get_db_session)],
):
    response.headers["Cache-Control"] = "private, no-store"
    owner = _actor(principal)
    try:
        source = await knowbase_v2().reading_reference(await token(), reference)
    except KnowbaseRefused as exc:
        raise _http(NotFound("Original reading unavailable")) from exc

    async def handle(draft: ReadingDraft | None = None) -> Preparation:
        try:
            return await prepare(web_workbench_store(session), owner, source, draft)
        except WorkbenchError as exc:
            raise _http(exc) from exc

    return handle


@router.get("/{reference}")
async def check(handle=Depends(context)) -> Preparation:
    return await handle()


@router.post("/{reference}")
async def save(draft: ReadingDraft, handle=Depends(context)) -> Preparation:
    return await handle(draft)
