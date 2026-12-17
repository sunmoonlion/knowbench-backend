"""KnowService lists and rechecks one signed-in person's workbench items."""

from functools import lru_cache
from hmac import compare_digest
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.center_pending import Location, Page
from app.application.dto.shared_preferences import identity_digest
from app.application.errors.exceptions import ForbiddenError, UnauthorizedError
from app.infrastructure.models.auth import AuthUser
from app.infrastructure.repositories.center_pending import list_pending, locate_pending
from app.infrastructure.security.oidc import OidcProviderClient
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.http.internal.host_guard import internal_host_only
from core.config import get_settings

router = APIRouter(
    prefix="/internal/v1/center/pending", dependencies=[Depends(internal_host_only)]
)
Database = Annotated[AsyncSession, Depends(get_db_session)]


@lru_cache(maxsize=1)
def _provider() -> OidcProviderClient:
    settings = get_settings()
    return OidcProviderClient(settings, settings.browser_profile("web"))


async def owner(
    response: Response,
    session: Database,
    authorization: str = Header(default=""),
    x_owner_digest: str = Header(default=""),
) -> UUID | None:
    response.headers["Cache-Control"] = "private, no-store"
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or len(token) > 16384 or " " in token:
        raise UnauthorizedError()
    settings = get_settings()
    caller = settings.knowservice_user_audience.strip()
    if not caller or not settings.web_casdoor_client_id:
        raise ForbiddenError()
    claims = await _provider().verify_access_token(
        token, audience=settings.web_casdoor_client_id
    )
    issuer, subject, org = claims.get("iss"), claims.get("sub"), claims.get("owner")
    if (
        not isinstance(issuer, str)
        or not issuer
        or not isinstance(subject, str)
        or not subject.strip()
        or not isinstance(org, str)
        or org not in settings.allowed_organizations("web")
        or claims.get("azp") != caller
        or claims.get("tokenType") != "access-token"
        or claims.get("isDeleted")
        or claims.get("isForbidden")
        or not x_owner_digest.isascii()
        or not compare_digest(identity_digest(issuer, subject), x_owner_digest)
    ):
        raise ForbiddenError()
    user = await session.scalar(
        select(AuthUser).where(AuthUser.subject == subject).with_for_update(read=True)
    )
    if not user:
        return None
    if (
        not user.active
        or user.surface != "web"
        or user.organization != org
        or user.issuer != issuer
    ):
        raise ForbiddenError()
    return user.id


Owner = Annotated[UUID | None, Depends(owner)]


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
