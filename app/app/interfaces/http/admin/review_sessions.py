"""Live assignment checks shared by intake desks. Presence is never authority."""

from typing import Annotated
from uuid import UUID

from fastapi import Cookie, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError
from app.domain.security import BrowserSession, Principal
from app.infrastructure.security.staff import live_staff, selected_staff
from app.infrastructure.storage.postgres import get_db_session
from app.infrastructure.storage.redis import get_redis
from app.interfaces.http.middleware.auth import (
    admin_auth_service,
    get_admin_browser_session,
    release_unassigned,
    require_knowbench_admin,
)
from core.config import get_settings


class JobRemoved(ForbiddenError):
    def __init__(self, roles):
        super().__init__(code="assignment_revoked")
        self.roles = roles


async def reviewing_staff(
    staff: Annotated[Principal, Depends(require_knowbench_admin)],
):
    try:
        yield staff
    except JobRemoved as exc:
        # The decision transaction has rolled back and no longer holds the row.
        await release_unassigned(staff.actor_id, exc.roles)
        raise


Staff = Annotated[Principal, Depends(reviewing_staff)]
Login = Annotated[BrowserSession, Depends(get_admin_browser_session)]
SID = Annotated[
    str, Cookie(alias=get_settings().browser_profile("admin").session_cookie_name)
]
DB = Annotated[AsyncSession, Depends(get_db_session)]


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


async def _selected(sid, who, expected=None):
    raw = await admin_auth_service.get_browser_session(sid)
    if not who or not raw or raw.principal.actor_id != who:
        raise ForbiddenError()
    # Rechecking under a decision lock must not start a competing write.
    roles = await live_staff(
        raw, get_settings(), authority=admin_auth_service, session_id=sid
    )
    if expected and expected not in roles:
        raise JobRemoved(roles)
    return selected_staff(raw, roles)


async def check_current(sid, staff, login):
    active = await _selected(sid, staff.actor_id, staff.roles[0])
    if active != login or active.principal != staff:
        raise ForbiddenError(code="assignment_changed")
    return active.principal


class ReviewerSessions:
    def __init__(self, role: str):
        self.role = role
        self.prefix = get_settings().app_slug + ":" + role.split(".")[-1] + "-presence:"

    async def remember(self, staff, sid):
        if staff.roles == (self.role,):
            await get_redis().client.set(self.prefix + str(staff.actor_id), sid, ex=120)

    async def peer(self, who):
        sid = await get_redis().client.get(self.prefix + str(who))
        if not sid:
            raise ForbiddenError(code="target_unavailable")
        active = await _selected(sid, who)
        if active.principal.roles != (self.role,):
            raise ForbiddenError(code="target_unavailable")
        return active.principal

    async def online(self, excluded):
        seen = set(excluded)
        async for key in get_redis().client.scan_iter(
            match=self.prefix + "*", count=50
        ):
            who = UUID(key.removeprefix(self.prefix))
            if who in seen:
                continue
            seen.add(who)
            try:
                candidate = await self.peer(who)
            except ForbiddenError:
                continue
            yield who, candidate

    async def candidates(self, row, staff, check):
        result = []
        async for who, candidate in self.online(
            {row.owner_actor_id, staff.actor_id, row.reviewer}
        ):
            try:
                await check(row, candidate, "receive")
            except ForbiddenError:
                continue
            result.append(
                dict(actor_id=who, name=candidate.display_name or str(who)[:8])
            )
        return sorted(result, key=lambda x: (x["name"], x["actor_id"]))
