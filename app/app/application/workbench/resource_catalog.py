"""Authorize before filtering, sorting, counting or resuming a personal list."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from unicodedata import normalize

from app.application.workbench.platform_programs import published
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.method_capabilities import ProgramCaller
from app.domain.workbench.platform_skills import newer
from app.domain.workbench.resource_catalog import (
    PersonalResourcePage,
    Resource,
    ResourceSearch,
)
from app.domain.workbench.skill_dependencies import SkillOperations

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


def _fold(text: str) -> str:
    return normalize("NFKC", text).strip().casefold()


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


def _origin(detail: dict[str, Any], locale: str) -> str | None:
    if source := detail.get("source"):
        return (
            (source["repository"] + "/" + source["path"]).rstrip("/")
            + " · "
            + source["commit"][:12]
        )
    zh = locale == "zh-CN"
    return {
        "platform": "平台提供" if zh else "Platform",
        "markdown": "Markdown 文件" if zh else "Markdown file",
        "zip": "ZIP 包" if zh else "ZIP archive",
        "written": "本人编写" if zh else "Written by me",
    }.get(detail.get("imported_from") or "", "来源待核" if zh else "Source unverified")


def _item(
    row: dict[str, Any], reviewed: SkillOperations, enabled: set[str], locale: str
) -> Resource:
    kind = row["kind"]
    detail = row["detail"]
    status = row["status"]
    account = version = origin = None
    purpose = ""
    if kind == "connection":
        kind = "mcp"
        account = detail["account_label"]
        origin = row.get("service_name")
        purpose = row.get("service_purpose", "")
        if status == "active" and row["id"] not in enabled:
            status = "no_operations"
    elif kind == "skill":
        origin = _origin(detail, locale)
        purpose = detail["description"][:240]
        version = detail["version"]
        if status == "active" and any(
            d["status"] != "available" for d in reviewed.dependencies(row)
        ):
            status = "missing_dependency"
    else:
        version = str(row["revision"])
        origin = "本人创建" if locale == "zh-CN" else "Created by me"
        purpose = detail.get("purpose", "")[:1000]
    return Resource(
        id=row["id"],
        kind=kind,
        name=(detail.get("display_name") or row["name"])
        if kind == "skill"
        else row["name"],
        purpose=purpose,
        origin=origin,
        account=account,
        revision=row["revision"],
        version=version,
        version_count=detail.get("version_count") if kind == "program" else None,
        program_callers=_callers(detail.get("caller_limits"))
        if kind == "program"
        else None,
        recommended_version=detail.get("recommended_version")
        if kind == "program"
        else None,
        status=status,
        has_update=bool(row.get("has_update")),
        attention=bool(row.get("has_update"))
        or bool(
            (sync := row.get("mcp_sync"))
            and (
                sync["pending"]
                or sync["held"]
                or sync["status"] in ("incomplete", "stale", "unknown")
            )
        )
        or status in ("disabled", "withdrawn", "deleting")
        and kind == "program"
        or detail.get("service_unavailable", False)
        or detail.get("program_notice", False)
        or status
        in (
            "reauth_required",
            "disconnected",
            "missing_dependency",
            "missing_contract",
            "no_operations",
        ),
        changed_at=row["updated_at"],
    )


async def search(
    svc: Capabilities, owner: str, query: ResourceSearch
) -> PersonalResourcePage:
    rows = await svc.repo.personal_resource_rows(owner)
    for row in rows:
        if row["kind"] == "skill" and newer(svc.platform_skills, row["detail"]):
            row["has_update"] = True
    reviewed = SkillOperations(svc.operations, rows)
    enabled = {a["id"] for a, _ in reviewed.active_tools()}
    items = list(_builtins(query.locale))
    items.extend(_item(row, reviewed, enabled, query.locale) for row in rows)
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
    term = _fold(query.term)
    ranked = []
    for item in items:
        if query.asset_id and item.id != query.asset_id:
            continue
        if (
            query.kind
            and item.kind != query.kind
            or query.attention
            and not item.attention
        ):
            continue
        fields = {
            _fold(s) for s in (item.name, item.purpose, item.account, item.origin) if s
        }
        if term and not any(term in s for s in fields):
            continue
        rank = (
            bool(term and term not in fields),
            not item.attention,
            -item.changed_at.timestamp() if item.changed_at else float("inf"),
            item.kind,
            str(item.id),
        )
        ranked.append((rank, item))
    ranked.sort(key=lambda pair: pair[0])
    revision = digest(
        [
            str(owner),
            query.model_dump(mode="json", exclude={"page", "revision"}),
            [(r.model_dump(mode="json"), licenses.get(r.id)) for _, r in ranked],
        ]
    )
    start = (query.page - 1) * query.limit
    if (query.revision and query.revision != revision) or (
        start and start >= len(ranked)
    ):
        raise StaleStateVersion("Resource list changed. Refresh from the first page.")
    return PersonalResourcePage(
        items=[r for _, r in ranked[start : start + query.limit]],
        total=len(ranked),
        revision=revision,
        checked_at=datetime.now(UTC),
    )
