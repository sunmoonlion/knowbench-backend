"""Update one login's current job, invalidating other forms without extending TTL."""

import logging
import secrets

from redis.exceptions import WatchError

from app.application.errors.exceptions import AppException, UnauthorizedError
from app.domain.security import BrowserSession
from app.domain.security.staff_policy import APP, VERSION
from app.infrastructure.storage.redis import get_redis
from core.config import get_settings

logger = logging.getLogger(__name__)


async def store_selection(
    sid: str | None, session: BrowserSession, role: str | None
) -> BrowserSession:
    if not sid:
        raise UnauthorizedError()
    key = get_settings().browser_profile("admin").session_key_prefix + sid
    def already_cleared(value: BrowserSession) -> bool:
        # Parallel requests can observe the same revocation. The later one may
        # reuse a cleared login, but must never clear a subsequent selection.
        return (
            role is None
            and session.selected_job is not None
            and value.selected_job is None
            and value.staff_version is None
            and value.principal == session.principal
            and value.staff_org == session.staff_org
            and value.staff_name == session.staff_name
            and value.csrf_token != session.csrf_token
        )

    # Preserve the existing expiration. A logout, another switch or a concurrent
    # session change must win over an old form, even from the same browser.
    try:
        async with get_redis().client.pipeline() as pipe:
            await pipe.watch(key)
            raw = await pipe.get(key)
            if not raw:
                raise UnauthorizedError()
            stored = BrowserSession.model_validate_json(raw)
            if already_cleared(stored):
                return stored
            if (
                stored.csrf_token != session.csrf_token
                or stored.principal.actor_id != session.principal.actor_id
                or stored.principal.subject != session.principal.subject
                or stored.principal.surface != "admin"
            ):
                raise AppException("staff_session_changed", 409)
            changed = stored.model_copy(
                update={
                    "selected_job": role,
                    "staff_version": VERSION if role else None,
                    "csrf_token": secrets.token_urlsafe(32),
                }
            )
            pipe.multi()
            pipe.set(key, changed.model_dump_json(), xx=True, keepttl=True)
            if not (await pipe.execute())[0]:
                raise UnauthorizedError()
    except WatchError:
        if role is None:
            latest = await get_redis().client.get(key)
            if not latest:
                raise UnauthorizedError() from None
            stored = BrowserSession.model_validate_json(latest)
            if already_cleared(stored):
                return stored
        raise AppException("staff_session_changed", 409) from None
    logger.info(
        "staff.selection app=%s actor=%s previous=%s current=%s policy=%s",
        APP,
        session.principal.actor_id,
        session.selected_job or "-",
        role or "-",
        VERSION,
    )
    return changed
