"""Only public definitions. Do not enumerate personal accounts or examine program source."""

from collections.abc import Iterator
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.application.workbench.public_operations import complete_public
from app.domain.security import Principal
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.public_specialties import PublicItem, PublicTarget
from app.domain.workbench.registry_sources import RegisteredSource
from app.domain.workbench.resource_catalog import Kind
from app.infrastructure.workbench.mcp_deployments import latest, registry, state
from app.infrastructure.workbench.mcp_intake import MANAGER, REVIEW, actor
from app.infrastructure.workbench.platform_skills import platform_catalog
from app.infrastructure.workbench.program_recommendations import VALID_CONTENT
from app.infrastructure.workbench.repository import WorkbenchRepository
from core.config import get_settings


def authorize(staff: Principal, kind: Kind) -> UUID:
    who = actor(staff, admin=True)
    if staff.roles != ((REVIEW,) if kind == "mcp" else (MANAGER,)):
        raise ForbiddenError()
    return who


def skills() -> Iterator[PublicItem]:
    for release in platform_catalog().values():
        offer = release.offer
        yield PublicItem(
            target=PublicTarget(
                kind="skill",
                source=offer.slug,
                entry="skill",
                revision=offer.release,
                definition=offer.sha256,
            ),
            name=offer.name,
            purpose=offer.description,
            version=offer.version,
        )


async def programs(db: AsyncSession, target: PublicTarget | None) -> list[PublicItem]:
    rows = await db.execute(
        text(f"""
        SELECT s.source_id,s.version,s.kind,s.name,s.digest,s.program_contract,s.platform_release
        FROM workbench_registry_sources s
        WHERE s.owner_actor_id IS NULL AND s.platform_release IS NOT NULL AND s.kind='script'
          AND s.withdrawn_at IS NULL AND s.disabled_at IS NULL AND s.deletion_id IS NULL
          AND (CAST(:id AS text) IS NULL OR (s.source_id::text=:id AND s.version=:v))
          AND {VALID_CONTENT}
        ORDER BY s.source_id, s.version DESC
        {"FOR SHARE OF s" if target else ""}"""),
        dict(
            id=target.source if target else None, v=target.revision if target else None
        ),
    )
    items = []
    for row in rows.mappings():
        source = RegisteredSource.model_validate(
            {k: row[k] for k in RegisteredSource.model_fields}
        )
        contract = source.program_contract
        if contract is None or row["platform_release"] != source.release_digest():
            continue
        for key in contract.entries():
            items.append(
                PublicItem(
                    target=PublicTarget(
                        kind="program",
                        source=str(source.source_id),
                        entry=key,
                        revision=source.version,
                        definition=row["platform_release"][7:],
                    ),
                    name=source.name,
                    purpose=contract.purpose,
                    version=str(source.version),
                )
            )
    return items


async def operations(db: AsyncSession, target: PublicTarget | None) -> list[PublicItem]:
    repo = WorkbenchRepository(db)
    items = []
    for spec in registry(get_settings()).values():
        if target and str(spec.service_id) != target.source:
            continue
        deployed = await latest(db, spec)
        if state(spec, deployed) != "ready":
            continue
        try:
            listing, tools = await complete_public(repo, spec, spec.revision, None)
        except NotFound:
            continue
        if listing["id"] != deployed.attempt:
            raise StaleStateVersion("Public service changed")
        for tool in tools:
            items.append(
                PublicItem(
                    target=PublicTarget(
                        kind="mcp",
                        source=str(spec.service_id),
                        entry=tool["name"],
                        revision=spec.revision,
                        definition=digest(tool),
                    ),
                    name=spec.name,
                    purpose=tool.get("description") or "",
                    version=str(spec.revision),
                )
            )
    return items


async def available(
    db: AsyncSession, kind: Kind, target: PublicTarget | None = None
) -> list[PublicItem]:
    if kind == "skill":
        items = list(skills())
    elif kind == "program":
        items = await programs(db, target)
    else:
        items = await operations(db, target)
    if target and not any(row.target == target for row in items):
        raise NotFoundError()
    return items
