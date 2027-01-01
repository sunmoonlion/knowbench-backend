"""Authorize before filtering, sorting, counting or resuming a personal list."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from app.application.classification_replica import Pending, Replica
from app.application.errors.exceptions import AppException, ServiceUnavailableError
from app.application.workbench.platform_programs import published
from app.domain.classification import Catalog, Selection
from app.domain.specialty_display import affiliation_paths
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import NotFound, StaleStateVersion, WorkbenchError
from app.domain.workbench.method_capabilities import ProgramCaller
from app.domain.workbench.resource_catalog import (
    LicensedEntry,
    PersonalResourcePage,
    Resource,
    ResourceEdit,
    ResourceSearch,
    ResourceTarget,
    SpecialtyReceipt,
    Unit,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


def _callers(
    limits: Iterable[ProgramCaller | None] | None,
) -> Literal["runtime", "codex", "both", "varies"] | None:
    available = set(limits or ())
    if not available:
        return None
    if len(available) > 1:
        return "varies"
    return available.pop() or "both"


def _builtins(locale: str) -> Iterator[Resource]:
    zh = locale == "zh-CN"
    yield Resource(
        id="materials",
        kind="mcp",
        status="task",
        name="资料mcp" if zh else "Materials MCP",
        purpose="阅读与检索原文" if zh else "Read and search source documents",
    )
    yield Resource(
        id="data",
        kind="mcp",
        status="task",
        name="取数mcp" if zh else "Data MCP",
        purpose="查询结构化数据" if zh else "Query structured data",
    )


async def current_catalog(client: Replica | None) -> Catalog:
    if client:
        try:
            return await client.refresh()
        except (AppException, Pending, ValueError, OSError) as exc:
            raise ServiceUnavailableError(code="classification_unavailable") from exc
    raise ServiceUnavailableError(code="classification_unavailable")


async def search(
    svc: Capabilities,
    owner: str,
    query: ResourceSearch,
    client: Replica | None = None,
    *,
    target: ResourceTarget | None = None,
) -> PersonalResourcePage:
    plan = None
    if query.classification:
        catalog = await current_catalog(client)
        if catalog.revision != query.classification.revision:
            raise StaleStateVersion("Check the current classification")
        try:
            plan = catalog.plan(query.classification.choices)
        except ValueError as exc:
            raise WorkbenchError("Check service industry and specialty") from exc
    items = list(_builtins(query.locale))
    licenses: dict[UUID, list[LicensedEntry]] = {}
    if query.kind in (None, "program"):
        subject = await svc.repo.subject_of_actor(owner)
        groups = {}
        for row in (
            await published(
                svc.formal_sources,
                subject,
                source_id=query.asset_id,
                lock=target is not None,
            )
        ).values():
            groups.setdefault(row.source.source_id, []).append(row)
        for sid, group in groups.items():
            first = group[0]
            src = first.source
            licenses[sid] = [
                LicensedEntry(
                    r.license.source.entry,
                    r.source.version,
                    r.source.program_contract.purpose,
                    r.source.digest,
                    r.license.basis,
                )
                for r in group
                if r.source.program_contract
            ]
            items.append(
                Resource(
                    id=sid,
                    kind="program",
                    name=src.name,
                    version=str(src.version),
                    origin="平台提供" if query.locale == "zh-CN" else "Platform",
                    purpose=src.program_contract.purpose,
                    status="active",
                    revision=src.version,
                    version_count=len(group),
                    program_callers=_callers(
                        r.source.program_contract.caller_limit
                        for r in group
                        if r.source.program_contract
                    ),
                    changed_at=first.registered_at,
                )
            )
    result = await svc.repo.resource_page(
        owner,
        query,
        svc.operations,
        {slug: release.offer.release for slug, release in svc.platform_skills.items()}
        if query.kind in (None, "skill")
        else {},
        [
            (item, licenses.get(item.id, []) if isinstance(item.id, UUID) else [])
            for item in items
        ],
        plan,
        target,
    )
    total = result.sources if query.view == "sources" else result.units
    revision = digest(
        [
            str(owner),
            query.model_dump(mode="json", exclude={"page", "revision"}),
            total,
            result.checksum,
        ]
    )
    start = (query.page - 1) * query.limit
    if (query.revision and query.revision != revision) or (start and start >= total):
        raise StaleStateVersion("Resource list changed. Refresh from the first page.")
    return PersonalResourcePage(
        items=result.items,
        source_count=result.sources,
        unit_count=result.units,
        skill_count=result.skills,
        total=total,
        revision=revision,
        checked_at=datetime.now(UTC),
    )


async def _authorized(svc: Capabilities, owner: str, target: ResourceTarget) -> Unit:
    if target.kind == "program":
        await svc.repo.lock_direct_source(owner, target.asset_id)
    else:
        await svc.repo.capability_asset(owner, str(target.asset_id), lock=True)
    page = await search(
        svc,
        owner,
        ResourceSearch(view="units", asset_id=target.asset_id, kind=target.kind),
        target=target,
    )
    if len(page.items) != 1 or not (unit := page.items[0].unit):
        raise NotFound("Resource unavailable")
    if unit.definition != target.definition or unit.revision != target.revision:
        raise StaleStateVersion("Check the current resource revision")
    return unit


async def classify(
    svc: Capabilities, owner: str, body: ResourceEdit, client: Replica | None
) -> SpecialtyReceipt:
    proof = digest(body.model_dump(mode="json"))
    async with svc.repo.transaction(independent=True):
        original = await svc.repo.resource_specialty_receipt(
            owner, body.operation, proof
        )
        unit = await _authorized(svc, owner, body.target)
        if original:
            return original
        if (
            unit.classification.revision if unit.classification else 0
        ) != body.expected_revision:
            raise StaleStateVersion("Check the latest classification")
        catalog = await current_catalog(client)
        if catalog.revision != body.classification_revision:
            raise StaleStateVersion("Check the current classification")
        try:
            groups = catalog.group(
                Selection(
                    revision=body.classification_revision,
                    service_industries=body.service_industries,
                    specialties=body.specialties,
                )
            )
        except ValueError as exc:
            raise WorkbenchError("Check service industry and specialty") from exc
        prior = unit.classification
        if (not prior and not groups) or (
            prior
            and prior.classification_revision == catalog.revision
            and {k: set(v) for k, v in prior.affiliations.items()}
            == {k: set(v) for k, v in groups.items()}
        ):
            raise StaleStateVersion("This classification is already current")
        return await svc.repo.save_resource_specialty(
            owner, body, proof, groups, affiliation_paths(catalog, groups)
        )


async def receipt(svc: Capabilities, owner: str, operation: UUID) -> SpecialtyReceipt:
    async with svc.repo.transaction():
        result = await svc.repo.resource_specialty_receipt(owner, operation)
        if not result:
            raise NotFound("Resource classification unavailable")
        await _authorized(svc, owner, result.target)
        return result
