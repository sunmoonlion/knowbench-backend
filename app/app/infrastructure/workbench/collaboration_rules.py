"""Owner settings are append-only. At admission the assignment stores its own copy."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.collaboration_rules import (
    Check,
    Limits,
    Proposal,
    Save,
    Settings,
)
from app.application.errors.exceptions import ConcurrencyConflictError, NotFoundError
from app.domain.security import Principal
from app.domain.workbench.collaboration_rules import DEFAULT_RULES, CollaborationRules
from app.infrastructure.workbench.registration_owner import verified_owner

_SELECT = """SELECT revision,mode,allow_requests,limits_version
    FROM workbench_collaboration_rules WHERE owner_id=:owner """


async def _read(
    db: AsyncSession, owner: UUID, op: UUID | None = None
) -> CollaborationRules:
    clause = " AND operation_id=:op" if op else " ORDER BY revision DESC LIMIT 1"
    row = (
        (await db.execute(text(_SELECT + clause), dict(owner=owner, op=op)))
        .mappings()
        .first()
    )
    if not row:
        if op:
            raise NotFoundError()
        return DEFAULT_RULES
    return CollaborationRules.model_validate(dict(row))


async def active_rules(db: AsyncSession, owner_id: str) -> CollaborationRules:
    owner = UUID(owner_id)
    # Same order as a settings change. Lock even before the owner's first revision.
    await db.execute(
        text("SELECT id FROM auth_user WHERE id=:owner FOR SHARE"), dict(owner=owner)
    )
    return await _read(db, owner)


async def settings(
    db: AsyncSession, user: Principal, op: UUID | None = None
) -> Settings:
    async with db.begin():
        owner = await verified_owner(db, user)
        return Settings(
            current=await _read(db, owner),
            limits=Limits(),
            saved=await _read(db, owner, op) if op else None,
        )


def _check(current: CollaborationRules, request: Proposal) -> Check:
    result = Check(current=current, limits=Limits(), issues=[])
    if request.expected_revision != current.revision:
        result.issues.append("revision_changed")
    if (
        request.limits_version != result.limits.version
        or request.preferences.mode not in result.limits.modes
    ):
        result.issues.append("platform_changed")
    if request.preferences.allow_requests and result.limits.default_only:
        result.issues.append("requests_unavailable")
    if request.preferences.mode == "single":
        result.issues.append("separate_member_blocked")
    return result


async def check(db: AsyncSession, user: Principal, request: Proposal) -> Check:
    async with db.begin():
        owner = await verified_owner(db, user)
        return _check(await _read(db, owner), request)


async def save(db: AsyncSession, user: Principal, request: Save) -> Settings:
    async with db.begin():
        owner = await verified_owner(db, user, write=True)
        current = await _read(db, owner)
        expected = CollaborationRules(
            revision=request.expected_revision + 1,
            limits_version=DEFAULT_RULES.limits_version,
            **request.preferences.model_dump(),
        )
        try:
            prior = await _read(db, owner, request.operation_id)
        except NotFoundError:
            prior = None
        if prior:
            if prior != expected or prior.limits_version != request.limits_version:
                raise ConcurrencyConflictError(
                    "Request changed", "rules_operation_conflict"
                )
            return Settings(current=current, limits=Limits(), saved=prior)
        checked = _check(current, request)
        if {"revision_changed", "platform_changed"}.intersection(checked.issues):
            raise ConcurrencyConflictError(
                "Review current settings", "rules_revision_conflict"
            )
        await db.execute(
            text("""
           INSERT INTO workbench_collaboration_rules
               (owner_id,revision,operation_id,mode,allow_requests,limits_version)
           VALUES (:owner,:revision,:operation,:mode,:allow_requests,:limits_version)
        """),
            dict(owner=owner, operation=request.operation_id, **expected.model_dump()),
        )
        return Settings(current=expected, limits=checked.limits, saved=expected)
