"""Recheck the account before private registration and collaboration changes."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError
from app.domain.security import Principal
from core.config import get_settings


async def verified_owner(
    db: AsyncSession, user: Principal, *, write: bool = False
) -> UUID:
    if (
        user.actor_type != "user"
        or user.surface != "web"
        or user.app != "knowbench"
        or not user.actor_id
        or not user.session_epoch
    ):
        raise ForbiddenError()
    # Follow the login allowlist at the transaction boundary. A staff
    # organization must not gain private access from overlapping configuration.
    settings = get_settings()
    organizations = settings.allowed_organizations(
        "web"
    ) - settings.allowed_organizations("admin")
    if not organizations:
        raise ForbiddenError()
    # Serialize this owner's edits and receipts, including two simultaneous creates.
    lock = " FOR UPDATE" if write else " FOR SHARE"
    actor = await db.scalar(
        text(
            """
        SELECT id FROM auth_user WHERE id=:id AND active AND session_epoch=:epoch
        AND issuer=:issuer AND subject=:subject AND surface='web'
        AND organization=ANY(CAST(:organizations AS text[]))
    """
            + lock
        ),
        dict(
            id=user.actor_id,
            epoch=user.session_epoch,
            issuer=user.issuer,
            subject=user.subject,
            organizations=sorted(organizations),
        ),
    )
    if actor is None or user.expires_at <= datetime.now(UTC):
        raise ForbiddenError()
    return user.actor_id
