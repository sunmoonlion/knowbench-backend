"""Read-only drill-down from a specific program version in the shared center."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Path, Query, Response

from app.application.dto.shared_preferences import identity_digest
from app.application.errors.exceptions import ServiceUnavailableError, UnauthorizedError
from app.application.workbench.program_references import check_owner, related
from app.domain.security import BrowserSession, Principal
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.program_references import DraftReferences, ProgramReferences
from app.infrastructure.external.program_references import draft_references
from app.interfaces.endpoints.capability_dependencies import service
from app.interfaces.endpoints.workbench_routes import _actor, _http
from app.interfaces.http.middleware.auth import (
    get_web_browser_session,
    get_web_current_user,
    web_auth_service,
)
from core.config import get_settings

router = APIRouter(
    prefix="/workbench/method-skill-center/sources/{source_id}/{version}"
)


def program(
    response: Response,
    source_id: UUID,
    version: Annotated[int, Path(ge=1, le=2147483647)],
    digest: Annotated[str, Query(pattern=r"^sha256:[a-f0-9]{64}$")],
) -> ProgramTarget:
    response.headers["Cache-Control"] = "private, no-store"
    return ProgramTarget(source_id=source_id, version=version, digest=digest)


Pin = Annotated[ProgramTarget, Depends(program)]


@router.get("/references")
async def program_references(
    target: Pin,
    page: int = Query(1, ge=1, le=2147483647),
    revision: str | None = Query(None, pattern=r"^[0-9a-f]{64}$"),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
) -> ProgramReferences:
    """Version details list the owner's frozen methods, Skill editions and sessions."""
    try:
        return await related(svc.repo, _actor(user), target, page, revision)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/draft-references")
async def draft_links(
    target: Pin,
    login: Annotated[BrowserSession, Depends(get_web_browser_session)],
    sid: Annotated[
        str, Cookie(alias=get_settings().browser_profile("web").session_cookie_name)
    ],
    after: UUID | None = None,
    svc=Depends(service),
) -> DraftReferences:
    """The author lists current KnowLab drafts without sending program code or a service identity."""
    settings = get_settings()
    user = login.principal
    if user.app != settings.app_slug or user.surface != "web" or not user.session_epoch:
        raise UnauthorizedError()
    actor = _actor(user)
    try:
        await check_owner(svc.repo, actor, target)
        audience = settings.knowlab_user_audience.strip()
        if not audience or not settings.knowlab_internal_url:
            raise ServiceUnavailableError(code="workshop_unconfigured")
        token = await web_auth_service.user_token(sid, audience=audience)
        page = await draft_references(
            settings.knowlab_internal_url,
            token,
            identity_digest(user.issuer, user.subject),
            target,
            after,
        )
        if await web_auth_service.get_browser_session(sid) != login:
            raise UnauthorizedError()
        await check_owner(svc.repo, actor, target)
        return page
    except WorkbenchError as exc:
        raise _http(exc) from exc
