"""Read a bounded page from the caller's pinned selection. No business dispatch."""

from __future__ import annotations

from time import monotonic_ns
from typing import TYPE_CHECKING, Any

from app.application.workbench import runtime_preparation
from app.application.workbench.gateway_helpers import check_output
from app.application.workbench.turn_inventory import revision
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.message_resources import check_binding
from app.domain.workbench.projects import ExecutionScene
from app.domain.workbench.resource_context import (
    MAX_SEARCHES,
    PAGE_BYTES,
    PAGE_SIZE,
    SEARCH,
    PageRequest,
    wire_bytes,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities

type Record = dict[str, Any]


def operation_ref(
    scope: str, selection_revision: int, key: str, edition: int, pin: str
) -> str:
    return digest([scope, selection_revision, key, edition, pin])


async def _candidates(
    svc: Capabilities, sid: str, selected: Record, term: str
) -> list[Record]:
    owner = selected["owner_actor_id"]
    runtime = selected["runtime"]
    message = runtime.get("message") or {}
    if (
        not runtime.get("discovery")
        or message.get("mode") != "session"
        or runtime.get("tools")
        or runtime.get("packages")
    ):
        raise Forbidden("Not a search turn")
    check_binding(message, selected)
    assets = await svc.repo.capability_assets(owner, lock=True)
    eligible = await svc.choices.eligible_formal_refs(
        owner, selected["detail"].get("formal_methods", [])
    )
    fresh = await svc.choices.view(owner, sid, selected, eligible=eligible)
    if fresh["method"] or not fresh["editable"]:
        raise Forbidden("This turn is no longer active")
    warnings: list[Record] = []
    methods = runtime_preparation.available_methods(
        fresh, ExecutionScene.CONVERSATION, warnings
    )
    tools, packages = runtime_preparation.asset_tools(
        svc, assets, fresh, {}, None, binding=message
    )
    await runtime_preparation.include_registered(
        svc, owner, methods, eligible, fresh["programs"], tools, warnings
    )
    if revision(tools, packages) != runtime["discovery"]:
        raise Forbidden("A candidate changed. Review the original selection")
    scope = runtime["scope_id"]
    rows: list[Record] = []
    by_id = {a["id"]: a for a in assets}
    for key, spec in sorted(tools.items()):
        tool = spec["tool"]
        name = tool["name"]
        desc = tool["description"]
        if term not in (name + " " + desc).casefold():
            continue
        row = {
            "kind": spec.get("execution_kind", "mcp"),
            "name": name,
            "summary": desc[:150],
            "abbreviated": len(desc) > 150,
        }
        if spec.get("connection_id") and not spec.get("execution_kind"):
            asset = by_id[spec["connection_id"]]
            row["effect"] = svc.library.operation(asset, tool).effect
            row["reference"] = operation_ref(
                scope,
                selected["revision"],
                key,
                asset["revision"],
                selected["detail"]["operation_pins"][key],
            )
        else:
            row["reference"] = digest([scope, key])
        rows.append(row)
    for key, pin in sorted(packages.items()):
        asset = by_id[key]
        desc = asset["detail"]["description"]
        if term in (asset["name"] + " " + desc).casefold():
            rows.append(
                {
                    "kind": "skill",
                    "name": asset["name"],
                    "edition": asset["detail"]["version"],
                    "reference": digest([scope, key, pin]),
                    "summary": desc[:150],
                    "abbreviated": len(desc) > 150,
                }
            )
    return rows


def _page(rows: list[Record], start: int, scope: str, query: str, left: int) -> Record:
    items: list[Record] = []
    page: Record = {
        "items": items,
        "matches": len(rows),
        "next_cursor": None,
        "remaining_pages": left,
    }
    for item in rows[start : start + PAGE_SIZE]:
        if wire_bytes(page) + wire_bytes(item) + 70 > PAGE_BYTES:
            if not items:
                raise Forbidden(
                    "Cannot provide this candidate within the summary limit"
                )
            break
        items.append(item)
    end = start + len(items)
    if end < len(rows) and left:
        page["next_cursor"] = digest([scope, query, end])
    return page


async def search(
    svc: Capabilities, sid: str, token: str, args: Record, meta: Record | None
) -> Record:
    begin = monotonic_ns()
    async with svc.gateway.verified_helper(sid, token, SEARCH, args, meta) as (
        selected,
        helper,
        invocation,
    ):
        request = PageRequest.model_validate(args)
        query = request.query.strip().casefold()
        runtime = selected["runtime"]
        pages = runtime.get("searches", {})
        previous = pages.get(invocation.key)
        if previous and previous["arguments"] != digest(args):
            raise Forbidden("Search call identifier was reused")
        if not runtime.get("discovery"):
            raise Forbidden("Search is outside this turn")
        limit = min(MAX_SEARCHES, runtime["load"]["pages"])
        if not previous and len(pages) >= limit:
            raise Forbidden("Search limit reached. Narrow the original selection")
        start = 0
        if request.cursor:
            match = next(
                (
                    v
                    for v in pages.values()
                    if v["cursor"] == request.cursor and v["query"] == digest(query)
                ),
                None,
            )
            if not match:
                raise Forbidden(
                    "This cursor does not belong to the current question and query"
                )
            start = match["end"]
        candidates = await _candidates(svc, sid, selected, query)
        left = previous["left"] if previous else limit - len(pages) - 1
        result = _page(candidates, start, runtime["scope_id"], query, left)
        check_output(helper, result)
        if not previous:
            pages[invocation.key] = {
                "arguments": digest(args),
                "query": digest(query),
                "end": start + len(result["items"]),
                "cursor": result["next_cursor"],
                "left": left,
                "operations": [
                    r["reference"] for r in result["items"] if r["kind"] == "mcp"
                ],
            }
            await svc.repo.capability_runtime(
                selected["owner_actor_id"], sid, {**runtime, "searches": pages}
            )
            await svc.repo.append_event(
                session_id=sid,
                kind="tool",
                event_type="capability/resource_search",
                payload={
                    "invocation": invocation.snapshot(),
                    "scope_id": runtime["scope_id"],
                    "registered_source": helper.model_dump(exclude={"contract"}),
                    "page": len(pages),
                    "count": len(result["items"]),
                    "bytes": wire_bytes(result),
                    "duration_ms": (monotonic_ns() - begin) // 1_000_000,
                },
            )
        return result
