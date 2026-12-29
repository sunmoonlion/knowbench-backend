from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Cookie, Depends, Header, Request
from starlette.concurrency import run_in_threadpool

from app.application.audit_context import get_context, set_actor
from app.application.errors.exceptions import (
    ForbiddenError,
    ServiceUnavailableError,
    UnauthorizedError,
)
from app.application.services.auth_service import AuthService
from app.bootstrap.auth import build_auth_service
from app.domain.security import BrowserSession, Principal
from app.domain.workbench.environment_review import REVIEWER
from app.infrastructure.security import ServiceIdentityVerifier
from app.infrastructure.security.staff import (
    authorize_action,
    selected_staff,
)
from app.infrastructure.security.staff import (
    live_staff as directory_staff,
)
from app.infrastructure.storage.postgres import get_postgres
from app.infrastructure.storage.staff_session import store_selection
from app.infrastructure.workbench.environment_review import release_reviews
from app.infrastructure.workbench.runtime_issues import ROLE, release
from app.infrastructure.workbench.special_agents import withdraw
from app.interfaces.http.workload import admit_verified_actor
from core.config import get_settings

_settings = get_settings()
_admin_profile = _settings.browser_profile("admin")
_web_profile = _settings.browser_profile("web")
admin_auth_service = build_auth_service("admin", _settings)
web_auth_service = build_auth_service("web", _settings)
service_identity_verifier = ServiceIdentityVerifier(_settings)


async def _session(
    *,
    service: AuthService,
    request: Request,
    session_id: str | None,
    csrf_token: str | None,
) -> BrowserSession:
    session = await service.get_browser_session(session_id)
    if session is None or session.principal.actor_type != "user":
        raise UnauthorizedError()
    service.validate_csrf(
        session=session,
        method=request.method,
        origin=request.headers.get("origin"),
        csrf_token=csrf_token,
    )
    set_actor(str(session.principal.actor_id))
    admit_verified_actor(request.scope, str(session.principal.actor_id))
    request.state.audit_context = get_context()
    return session


async def live_staff(session: BrowserSession, settings, *, authority, session_id):
    roles = await directory_staff(
        session, settings, authority=authority, session_id=session_id
    )
    await release_unassigned(session.principal.actor_id, roles)
    return roles


async def release_unassigned(actor, roles):
    # Active selection can be a different job. A failed directory read never
    # reaches here and is not evidence that an assignment was withdrawn.
    if actor and (ROLE not in roles or REVIEWER not in roles):
        async with get_postgres().session_factory() as db:
            if ROLE not in roles:
                await withdraw(db, actor)
                await release(db, actor)
            if REVIEWER not in roles:
                await release_reviews(db, actor)


async def get_admin_browser_session(
    request: Request,
    auth_session_id: str | None = Cookie(
        default=None, alias=_admin_profile.session_cookie_name
    ),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> BrowserSession:
    session = await _session(
        service=admin_auth_service,
        request=request,
        session_id=auth_session_id,
        csrf_token=csrf_token,
    )
    if request.url.path == "/api/auth/admin/logout" and request.method == "POST":
        return session
    roles = await live_staff(
        session, _settings, authority=admin_auth_service, session_id=auth_session_id
    )
    request.state.staff_roles = roles
    current = selected_staff(session, roles)
    if session.selected_job and not current.principal.roles:
        # Once observed, revocation must survive reassignment to the same role.
        cleared = await store_selection(auth_session_id, session, None)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            raise ForbiddenError(code="assignment_revoked")
        current = selected_staff(cleared, roles)
    return current


async def get_web_browser_session(
    request: Request,
    auth_session_id: str | None = Cookie(
        default=None, alias=_web_profile.session_cookie_name
    ),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> BrowserSession:
    return await _session(
        service=web_auth_service,
        request=request,
        session_id=auth_session_id,
        csrf_token=csrf_token,
    )


async def get_web_session_check(
    session: Annotated[BrowserSession, Depends(get_web_browser_session)],
    session_cookie: str | None = Cookie(
        default=None, alias=_web_profile.session_cookie_name
    ),
) -> Callable[[], Awaitable[bool]]:
    """A stream belongs to one login. Never renew or switch it in place."""

    async def current() -> bool:
        return await web_auth_service.get_browser_session(session_cookie) == session

    return current


async def get_web_knowbase_token_provider(
    session: Annotated[BrowserSession, Depends(get_web_browser_session)],
    session_cookie: str | None = Cookie(
        default=None, alias=_web_profile.session_cookie_name
    ),
) -> Callable[[], Awaitable[str]]:
    """调 knowbase 用户资料用的用户令牌（SDD 0043）：这个会话的访问令牌换来的，真要用时
    才换（内置专家的委托用不着）。

    先过会话与 CSRF 的检查（依赖 get_web_browser_session）；没配 knowbase 就 503。
    参数不叫 session_id：挂在 /sessions/{session_id}/… 上时会和路径参数撞名。
    """
    del session

    async def provide() -> str:
        audience = get_settings().knowbase_user_audience.strip()
        if not audience:
            raise ServiceUnavailableError(
                "knowbase is not configured", code="knowbase_unconfigured"
            )
        return await web_auth_service.user_token(session_cookie, audience=audience)

    return provide


async def get_admin_current_user(
    session: Annotated[BrowserSession, Depends(get_admin_browser_session)],
) -> Principal:
    return session.principal


async def get_web_current_user(
    session: Annotated[BrowserSession, Depends(get_web_browser_session)],
) -> Principal:
    return session.principal


async def require_knowbench_admin(
    session: Annotated[BrowserSession, Depends(get_admin_browser_session)],
    request: Request,
) -> Principal:
    await run_in_threadpool(authorize_action, request, session.principal)
    return session.principal


async def get_internal_service_principal(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> Principal:
    scheme, _, encoded = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not encoded or " " in encoded:
        raise UnauthorizedError(
            "A Bearer service identity is required", code="service_auth_required"
        )
    principal = await service_identity_verifier.verify(
        encoded, required_scopes=frozenset()
    )
    set_actor(principal.subject)
    request.state.audit_context = get_context()
    return principal


def require_internal_scopes(*required: str) -> Callable[..., Awaitable[Principal]]:
    required_set = frozenset(required)

    async def dependency(
        request: Request,
        authorization: str | None = Header(default=None, alias="Authorization"),
    ) -> Principal:
        scheme, _, encoded = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not encoded or " " in encoded:
            raise UnauthorizedError(
                "A Bearer service identity is required",
                code="service_auth_required",
            )
        principal = await service_identity_verifier.verify(
            encoded, required_scopes=required_set
        )
        set_actor(principal.subject)
        request.state.audit_context = get_context()
        return principal

    return dependency
