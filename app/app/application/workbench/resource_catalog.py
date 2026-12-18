"""Authorize before filtering, sorting, counting or resuming a personal list."""

from datetime import UTC, datetime
from unicodedata import normalize

from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.resource_catalog import (
    PersonalResourcePage,
    Resource,
    ResourceSearch,
)
from app.domain.workbench.skill_dependencies import skill_dependencies


def _fold(text):
    return normalize("NFKC", text).strip().casefold()


def _builtins(locale):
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


def _item(row, connections):
    kind = row["kind"]
    detail = row["detail"]
    status = row["status"]
    account = version = None
    purpose = ""
    if kind == "connection":
        kind = "mcp"
        account = detail["account_label"]
        tools = detail.get("tools", [])
        if status == "active" and not tools:
            status = "no_operations"
        if tools:
            purpose = tools[0].get("description", "")[:240]
    elif kind == "skill":
        purpose = detail["description"][:240]
        version = detail["version"]
        if status == "active" and any(
            d["status"] != "available" for d in skill_dependencies(row, connections)
        ):
            status = "missing_dependency"
    else:
        version = str(row["revision"])
    return Resource(
        id=row["id"],
        kind=kind,
        name=row["name"],
        purpose=purpose,
        account=account,
        revision=row["revision"],
        version=version,
        status=status,
        attention=bool(
            (sync := row.get("mcp_sync"))
            and (
                sync["pending"]
                or sync["held"]
                or sync["status"] in ("incomplete", "stale", "unknown")
            )
        )
        or status
        in ("reauth_required", "disconnected", "missing_dependency", "no_operations"),
        changed_at=row["updated_at"],
    )


async def search(repo, owner: str, query: ResourceSearch) -> PersonalResourcePage:
    rows = await repo.personal_resource_rows(owner)
    connections = [r for r in rows if r["kind"] == "connection"]
    items = list(_builtins(query.locale))
    items.extend(_item(row, connections) for row in rows)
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
        fields = {_fold(s) for s in (item.name, item.purpose, item.account) if s}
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
            [r.model_dump(mode="json") for _, r in ranked],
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
