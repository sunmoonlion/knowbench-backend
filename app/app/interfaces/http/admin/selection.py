"""Select one verified Casdoor job per login. Never persist directory grants."""

from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    UnauthorizedError,
)
from app.domain.security import BrowserSession
from app.domain.security.staff_policy import VERSION
from app.infrastructure.storage.staff_session import store_selection
from app.interfaces.http.middleware.auth import get_admin_browser_session
from core.config import get_settings

router = APIRouter(prefix="/auth/admin")
profile = get_settings().browser_profile("admin")
Current = Annotated[BrowserSession, Depends(get_admin_browser_session)]


class ChooseRole(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: str = Field(min_length=1, max_length=128)
    version: str = Field(min_length=64, max_length=64)


class StaffChoices(BaseModel):
    assigned: tuple[str, ...]
    csrf_token: str
    current: str | None
    version: str


@router.get("/staff")
async def staff_choices(
    request: Request, response: Response, session: Current
) -> StaffChoices:
    response.headers["Cache-Control"] = "private, no-store"
    return StaffChoices(
        csrf_token=session.csrf_token,
        assigned=request.state.staff_roles,
        current=next(iter(session.principal.roles), None),
        version=VERSION,
    )


@router.post("/staff", status_code=204)
async def select_staff(
    choice: ChooseRole,
    request: Request,
    session: Current,
    sid: str | None = Cookie(default=None, alias=profile.session_cookie_name),
) -> Response:
    if not sid:
        raise UnauthorizedError()
    if choice.version != VERSION:
        raise AppException("staff_policy_changed", 409)
    if choice.role not in request.state.staff_roles:
        raise ForbiddenError(code="assignment_revoked")
    await store_selection(sid, session, choice.role)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
