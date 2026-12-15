from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.models.base import Base, TimestampMixin, UUIDMixin


class AuthUser(UUIDMixin, TimestampMixin, Base):
    """Local authorization binding keyed by the provider subject (issuer recorded)."""

    __tablename__ = "auth_user"

    session_epoch: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="1"
    )
    organization: Mapped[str | None] = mapped_column(Text)
    surface: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false()
    )
    issuer: Mapped[str] = mapped_column(Text, nullable=False)
    subject: Mapped[str] = mapped_column(String(512), nullable=False)
    username: Mapped[str | None] = mapped_column(String(255))
    email: Mapped[str | None] = mapped_column(String(320))
    display_name: Mapped[str | None] = mapped_column(String(256))
    roles: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    scopes: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)

    __table_args__ = (
        CheckConstraint(
            "NOT active OR (organization IS NOT NULL "
            "AND btrim(organization) <> '' AND surface IS NOT NULL "
            "AND surface IN ('web','admin'))",
            name="verified_binding",
        ),
        UniqueConstraint("subject", name="uq_auth_user_subject"),
        Index("ix_auth_user_subject", "subject"),
    )
