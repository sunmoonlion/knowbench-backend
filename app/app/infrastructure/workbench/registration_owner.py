"""Recheck the account before private registration and collaboration changes."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError
from app.domain.security import Principal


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
    # Serialize this owner's edits and receipts, including two simultaneous creates.
    lock = " FOR UPDATE" if write else " FOR SHARE"
    actor = await db.scalar(
        text(
            """
        SELECT id FROM auth_user WHERE id=:id AND active AND session_epoch=:epoch
        AND issuer=:issuer AND subject=:subject AND surface='web' AND organization='sunmoonai'
    """
            + lock
        ),
        dict(
            id=user.actor_id,
            epoch=user.session_epoch,
            issuer=user.issuer,
            subject=user.subject,
        ),
    )
    if actor is None or user.expires_at <= datetime.now(UTC):
        raise ForbiddenError()
    return user.actor_id
