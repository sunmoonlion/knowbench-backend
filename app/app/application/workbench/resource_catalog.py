"""Authorize before filtering, sorting, counting or resuming a personal list."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, TypedDict
from uuid import UUID

from pydantic import JsonValue

from app.application.classification_replica import Pending, Replica
from app.application.errors.exceptions import AppException, ServiceUnavailableError
from app.application.workbench.platform_programs import Edition, published
from app.domain.classification import Catalog, Filter, Selection
from app.domain.specialty_display import affiliation_paths
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import NotFound, StaleStateVersion, WorkbenchError
from app.domain.workbench.method_capabilities import ProgramCaller
from app.domain.workbench.program_controls import ProgramListing
from app.domain.workbench.resource_catalog import (
    CandidateSource,
    Classification,
    Kind,
    LicensedEntry,
    PersonalResourcePage,
    Resource,
    ResourceAffiliation,
    ResourceEdit,
    ResourcePlan,
    ResourceRows,
    ResourceSearch,
    ResourceTarget,
    SpecialtyReceipt,
    Unit,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities
    from app.application.workbench.formal_methods import FormalMethods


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


async def _rows(
    svc: Capabilities | FormalMethods,
    owner: str,
    query: ResourceSearch,
    editions: Iterable[Edition],
    *,
    plan: ResourcePlan | None = None,
    target: ResourceTarget | None = None,
    detail: bool = False,
    releases: dict[str, int] | None = None,
) -> ResourceRows:
    items = list(_builtins(query.locale)) if not query.asset_id else []
    licenses: dict[UUID, list[LicensedEntry]] = {}
    groups: dict[UUID, list[Edition]] = {}
    for row in editions:
        groups.setdefault(row.source.source_id, []).append(row)
    for sid, group in groups.items():
        first = group[0]
        src = first.source
        if src.program_contract is None:
            raise NotFound("Program contract unavailable")
        limits: list[ProgramCaller | None] = []
        licenses[sid] = []
        for r in group:
            if contract := r.source.program_contract:
                limits.append(contract.caller_limit)
                licenses[sid].append(
                    LicensedEntry(
                        r.license.source.entry,
                        r.source.version,
                        contract.purpose,
                        r.source.digest,
                        r.license.basis,
                        r.source.release_digest()[7:],
                        {}
                        if contract.alternatives
                        else {
                            "name": r.source.name,
                            "purpose": contract.purpose,
                            **{
                                k: value
                                for k, schema in (
                                    ("input", contract.input_schema),
                                    ("output", contract.output_schema),
                                )
                                if isinstance(value := schema.get("title"), str)
                            },
                        },
                    )
                )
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
                program_callers=_callers(limits),
                changed_at=first.registered_at,
            )
        )
    return await svc.repo.resource_page(
        owner,
        query,
        svc.operations,
        releases or {},
        [
            (item, licenses.get(item.id, []) if isinstance(item.id, UUID) else [])
            for item in items
        ],
        plan,
        target,
        detail=detail,
    )


def browse(client: Replica | None) -> ResourcePlan | None:
    # Reading a detail must never refresh permissions or initiate an Agent turn.
    return ResourcePlan(client.current, None) if client and client.current else None


async def source_units(
    svc: Capabilities,
    owner: str,
    kind: Kind,
    source_id: UUID,
    editions: Iterable[Edition] = (),
    *,
    client: Replica | None = None,
) -> dict[int, dict[str, Unit]]:
    """Resolve the very same authorized units as the directory, keyed by exact edition."""
    query = ResourceSearch(kind=kind, asset_id=source_id, view="units")
    rows = await _rows(svc, owner, query, editions, plan=browse(client), detail=True)
    result: dict[int, dict[str, Unit]] = {}
    for item in rows.items:
        if unit := item.unit:
            result.setdefault(unit.revision, {})[unit.entry] = unit
    return result


async def program_versions(
    svc: Capabilities,
    owner: str,
    subject: str | None,
    source_id: UUID,
    revision: int,
    client: Replica | None = None,
) -> list[ProgramListing]:
    editions = await published(svc.formal_sources, subject, source_id=source_id)
    if editions:
        entries = await source_units(
            svc, owner, "program", source_id, editions.values(), client=client
        )
        items = [
            row.listing(entries.get(row.source.version, {}))
            for row in editions.values()
        ]
        if items[0].version != revision:
            raise StaleStateVersion("Reload available program versions")
        return items
    sources = await svc.repo.program_versions(owner, source_id, revision)
    entries = await source_units(svc, owner, "program", source_id, client=client)
    return [
        ProgramListing.model_validate({**row, "units": entries.get(row["version"], {})})
        for row in sources
    ]


async def resource_plan(
    criterion: Filter | None, client: Replica | None
) -> ResourcePlan | None:
    if not criterion:
        return None
    catalog = await current_catalog(client)
    if catalog.revision != criterion.revision:
        raise StaleStateVersion("Check the current classification")
    try:
        return ResourcePlan(catalog, catalog.plan(criterion.choices))
    except ValueError as exc:
        raise WorkbenchError("Check service industry and specialty") from exc


async def search(
    svc: Capabilities,
    owner: str,
    query: ResourceSearch,
    client: Replica | None = None,
    *,
    target: ResourceTarget | None = None,
) -> PersonalResourcePage:
    plan = await resource_plan(query.classification, client) or browse(client)
    editions = {}
    if query.kind in (None, "program"):
        editions = await published(
            svc.formal_sources,
            await svc.repo.subject_of_actor(owner),
            source_id=query.asset_id,
            lock=target is not None,
        )
    result = await _rows(
        svc,
        owner,
        query,
        editions.values(),
        plan=plan,
        target=target,
        releases={
            slug: release.offer.release for slug, release in svc.platform_skills.items()
        }
        if query.kind in (None, "skill")
        else None,
    )
    return _page(owner, query, result)


def _page(
    owner: str, query: ResourceSearch, result: ResourceRows
) -> PersonalResourcePage:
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


UnitRef = tuple[Kind, str, int, str]


class Match(TypedDict):
    paths: list[str]
    suggestions: list[str]


class SourceCatalog(TypedDict):
    items: list[dict[str, JsonValue]]
    labels: list[dict[str, str | bool] | None]
    specialty_matches: dict[str, Match] | None


async def workshop_matches(
    svc: FormalMethods,
    owner: str,
    plan: ResourcePlan | None,
    editions: Iterable[Edition],
    refs: dict[UnitRef, int],
) -> dict[str, Match] | None:
    if plan is None:
        return None
    matches: dict[str, Match] = {}
    if not refs:
        return matches
    # Use the directory's normal bounded pages and stop if its evidence changes between reads.
    query = ResourceSearch(
        view="units",
        limit=50,
        within=tuple(
            CandidateSource(kind=k, asset_id=UUID(asset), revision=v, entry=e)
            for k, asset, v, e in refs
        ),
    )
    while True:
        page = _page(owner, query, await _rows(svc, owner, query, editions, plan=plan))
        for row in page.items:
            if unit := row.unit:
                i = refs[row.kind, str(row.id), unit.revision, unit.entry]
                match = matches.setdefault(str(i), Match(paths=[], suggestions=[]))
                confirmed, suggestions = match["paths"], match["suggestions"]
                if selected := unit.classification or unit.public_classification:
                    for path in selected.paths:
                        if path not in confirmed:
                            confirmed.append(path)
                        if path in suggestions:
                            suggestions.remove(path)
                elif unit.suggestion:
                    suggestions.extend(
                        p
                        for p in unit.suggestion.paths
                        if p not in confirmed and p not in suggestions
                    )
        if query.page * query.limit >= page.total:
            return matches
        query = query.model_copy(
            update={"page": query.page + 1, "revision": page.revision}
        )


async def _authorized(
    svc: Capabilities, owner: str, target: ResourceTarget, client: Replica | None = None
) -> Unit:
    if target.kind == "program":
        await svc.repo.lock_direct_source(owner, target.asset_id)
    else:
        await svc.repo.capability_asset(owner, str(target.asset_id), lock=True)
    page = await search(
        svc,
        owner,
        ResourceSearch(view="units", asset_id=target.asset_id, kind=target.kind),
        client,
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
        unit = await _authorized(svc, owner, body.target, client)
        if original:
            return original
        return await _save_choice(
            svc, owner, unit, body, proof, await current_catalog(client)
        )


async def initial_choice(
    svc: Capabilities,
    owner: str,
    unit: Unit,
    kind: Kind,
    asset_id: UUID,
    operation: UUID,
    choice: ResourceAffiliation,
    proof: str,
    catalog: Catalog,
) -> SpecialtyReceipt:
    """Use the locked version and transaction of the originating registration."""
    body = ResourceEdit(
        **choice.model_dump(),
        expected_revision=0,
        operation=operation,
        target=ResourceTarget(
            kind=kind,
            asset_id=asset_id,
            revision=unit.revision,
            entry=unit.entry,
            definition=unit.definition,
        ),
    )
    return await _save_choice(svc, owner, unit, body, proof, catalog)


async def _save_choice(
    svc: Capabilities,
    owner: str,
    unit: Unit,
    body: ResourceEdit,
    proof: str,
    catalog: Catalog,
) -> SpecialtyReceipt:
    if (
        unit.classification.revision if unit.classification else 0
    ) != body.expected_revision:
        raise StaleStateVersion("Check the latest classification")
    groups = checked_groups(
        catalog,
        body,
        unit.classification or unit.public_classification,
        suggested=unit.suggestion is not None
        and unit.suggestion.classification_revision == catalog.revision,
    )
    return await svc.repo.save_resource_specialty(
        owner, body, proof, groups, affiliation_paths(catalog, groups)
    )


def checked_groups(
    catalog: Catalog,
    body: ResourceAffiliation,
    prior: Classification | None,
    *,
    suggested: bool = False,
) -> dict[str, list[str]]:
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
    if (not prior and not groups and not suggested) or (
        prior
        and prior.classification_revision == catalog.revision
        and {k: set(v) for k, v in prior.affiliations.items()}
        == {k: set(v) for k, v in groups.items()}
    ):
        raise StaleStateVersion("This classification is already current")
    return groups


async def receipt(svc: Capabilities, owner: str, operation: UUID) -> SpecialtyReceipt:
    async with svc.repo.transaction():
        result = await svc.repo.resource_specialty_receipt(owner, operation)
        if not result:
            raise NotFound("Resource classification unavailable")
        await _authorized(svc, owner, result.target)
        return result
