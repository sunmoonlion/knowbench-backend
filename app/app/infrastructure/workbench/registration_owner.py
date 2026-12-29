"""Recheck the account before private registration and collaboration changes."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError
from app.domain.security import Principal
from core.config import get_settings


def private_organizations() -> list[str]:
    settings = get_settings()
    return sorted(
        settings.allowed_organizations("web") - settings.allowed_organizations("admin")
    )


async def operator_owner(
    db: AsyncSession, *, subject: str | None, email: str | None
) -> str:
    """Serialize explicit operator enrollment on the current web account."""
    if bool(subject) == bool(email):
        raise ValueError("choose exactly one identity")
    clause = "subject=:identity" if subject else "email=:identity"
    rows = (
        await db.execute(
            text(f"""SELECT id,active,organization,surface FROM auth_user
          WHERE {clause} ORDER BY id LIMIT 2 FOR UPDATE"""),
            dict(identity=subject or email),
        )
    ).all()
    if not rows:
        raise ValueError("identity not found: the user must log in once first")
    if len(rows) != 1:
        raise ValueError("email matches multiple accounts; use --subject")
    actor = rows[0]
    if (
        not actor.active
        or actor.surface != "web"
        or actor.organization not in private_organizations()
    ):
        raise ValueError("an active user account is required")
    return str(actor.id)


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
    organizations = private_organizations()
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
