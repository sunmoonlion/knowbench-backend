"""Authorize before filtering, sorting, counting or resuming a personal list."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from app.application.workbench.platform_programs import published
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.method_capabilities import ProgramCaller
from app.domain.workbench.resource_catalog import (
    PersonalResourcePage,
    Resource,
    ResourceSearch,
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


async def search(
    svc: Capabilities, owner: str, query: ResourceSearch
) -> PersonalResourcePage:
    items = list(_builtins(query.locale))
    licenses = {}
    if query.kind in (None, "program"):
        subject = await svc.repo.subject_of_actor(owner)
        groups = {}
        for row in (
            await published(svc.formal_sources, subject, source_id=query.asset_id)
        ).values():
            groups.setdefault(row.source.source_id, []).append(row)
        for sid, group in groups.items():
            first = group[0]
            src = first.source
            licenses[sid] = [r.license.basis for r in group]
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
    page, total, checksum = await svc.repo.resource_page(
        owner,
        query,
        svc.operations,
        {slug: release.offer.release for slug, release in svc.platform_skills.items()}
        if query.kind in (None, "skill")
        else {},
        [(item, licenses.get(item.id)) for item in items],
    )
    revision = digest(
        [
            str(owner),
            query.model_dump(mode="json", exclude={"page", "revision"}),
            total,
            checksum,
        ]
    )
    start = (query.page - 1) * query.limit
    if (query.revision and query.revision != revision) or (start and start >= total):
        raise StaleStateVersion("Resource list changed. Refresh from the first page.")
    return PersonalResourcePage(
        items=page,
        total=total,
        revision=revision,
        checked_at=datetime.now(UTC),
    )
