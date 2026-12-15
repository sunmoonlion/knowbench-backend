"""Local users in PostgreSQL."""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import text

from app.application.errors.exceptions import ForbiddenError
from app.infrastructure.storage.postgres import get_postgres

UPSERT_USER = text(
    """
    INSERT INTO auth_user (
        id, issuer, subject, organization, surface, active,
        username, email, display_name, roles, scopes
    )
    VALUES (
        :id, :issuer, :subject, :organization, :surface, true,
        :username, :email, :display_name,
        CAST(:roles AS jsonb), CAST(:scopes AS jsonb)
    )
    ON CONFLICT (subject) DO UPDATE SET
        username = EXCLUDED.username,
        email = EXCLUDED.email,
        display_name = EXCLUDED.display_name,
        roles = EXCLUDED.roles,
        scopes = EXCLUDED.scopes,
        updated_at = NOW()
    WHERE auth_user.active AND auth_user.issuer=EXCLUDED.issuer
      AND auth_user.organization=EXCLUDED.organization
      AND auth_user.surface=EXCLUDED.surface
    RETURNING id, session_epoch, email, display_name, roles, scopes
    """
)


class SqlUserDirectory:
    """Looks the pool up on every call: it is built before PostgreSQL is initialized."""

    async def is_active(
        self,
        *,
        actor_id: str,
        issuer: str,
        subject: str,
        surface: str,
        organizations: list[str],
        session_epoch: int,
    ) -> bool:
        async with get_postgres().session_factory() as session:
            return bool(
                await session.scalar(
                    text("""
                SELECT EXISTS (SELECT 1 FROM auth_user WHERE id=:id AND active
                AND session_epoch=:session_epoch
                AND issuer=:issuer AND subject=:subject AND surface=:surface
                AND organization=ANY(CAST(:organizations AS text[])))
            """),
                    dict(
                        id=uuid.UUID(actor_id),
                        issuer=issuer,
                        subject=subject,
                        surface=surface,
                        organizations=organizations,
                        session_epoch=session_epoch,
                    ),
                )
            )

    async def upsert(
        self,
        *,
        issuer: str,
        subject: str,
        organization: str,
        surface: str,
        username: str,
        email: str | None,
        display_name: str | None,
        roles: list[str],
        scopes: list[str],
    ) -> dict[str, Any]:
        async with get_postgres().session_factory() as session:
            result = await session.execute(
                UPSERT_USER,
                {
                    "id": uuid.uuid4(),
                    "issuer": issuer,
                    "subject": subject,
                    "organization": organization,
                    "surface": surface,
                    "username": username,
                    "email": email,
                    "display_name": display_name,
                    "roles": json.dumps(roles, separators=(",", ":")),
                    "scopes": json.dumps(scopes, separators=(",", ":")),
                },
            )
            row = result.mappings().one_or_none()
            if row is None:
                raise ForbiddenError(
                    "Account binding unavailable", code="binding_unavailable"
                )
            await session.commit()
        return dict(row)
