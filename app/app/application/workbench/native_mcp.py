"""One Codex tool permission. The broker separately verifies any business action."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.method_capabilities import check_runtime_method
from app.application.workbench.skill_use import FIELD
from app.domain.workbench.capabilities import tool_key
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.native_approval import digest
from app.domain.workbench.native_registry import MCP_ELICITATION, MCP_TOOL_CALL
from app.domain.workbench.resource_delegation import ResourceDelegationCatalog

SERVER = "sunmoon_capabilities"
TITLE = "Codex 执行许可｜调用 MCP 工具"
REASON = "仅允许 Codex 本次向工作台请求所列工具。仍须核对资源授权和业务审批。"
OPTIONS = (
    {"id": "accept", "label": "允许本次"},
    {"id": "decline", "label": "拒绝本次"},
)


def permission_id(row: dict[str, Any]) -> UUID | None:
    """A resolved native answer is separate from the connector's business approval."""
    permission = row.get("native_permission")
    if not permission:
        return None
    d = row["d"]
    mcp = permission["mcp"]
    tool = (d.get("tool") or {}).get("name")
    if (
        not isinstance(mcp, dict)
        or not isinstance(d.get("arguments"), dict)
        or not tool
        or not d.get("connection_id")
        or d["invocation"].get("server") != SERVER
        or mcp.get("tool_key") != tool_key(d["connection_id"], tool)
        or mcp.get("operation") != tool
        or mcp.get("revision") != d.get("revision")
        or mcp.get("service") != d.get("connection_name")
        or mcp.get("account") != d.get("account_label")
    ):
        return None
    args = dict(d["arguments"])
    if basis := d.get("skill_basis"):
        args[FIELD] = basis["skill_id"]
    if mcp.get("arguments_digest") != digest(args):
        return None
    return UUID(str(permission["id"]))


def subject(proposal: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    return {
        **proposal,
        "method": MCP_ELICITATION,
        "registry_action": MCP_TOOL_CALL,
        "category": MCP_TOOL_CALL,
        "approval_kind": "codex",
        "threadId": params["threadId"],
        "turnId": params["turnId"],
        "reason": REASON,
    }


async def proposal(
    repo: WorkbenchStore,
    session: dict[str, Any],
    params: dict[str, Any],
    *,
    lock: bool = False,
    delegations: ResourceDelegationCatalog | None = None,
) -> dict[str, Any] | None:
    meta = params.get("_meta")
    if not isinstance(meta, dict) or meta.get("codex_approval_kind") != MCP_TOOL_CALL:
        return None
    thread, turn, tool = (
        params.get("threadId"),
        params.get("turnId"),
        meta.get("tool_name"),
    )
    args = meta.get("tool_params")
    if (
        params.get("mode") != "form"
        or params.get("requestedSchema") != {"type": "object", "properties": {}}
        or params.get("serverName") != SERVER
        or not isinstance(thread, str)
        or not isinstance(turn, str)
        or not isinstance(tool, str)
        or not all(k.strip() and len(k) <= 200 for k in (thread, turn, tool))
        or session.get("thread_id") != thread
        or session.get("archived_at")
        or not isinstance(args, dict)
    ):
        return None
    owner, sid = str(session["owner_actor_id"]), str(session["id"])
    try:
        selected = (
            await repo.capability_selection(owner, sid, lock=True)
            if lock
            else await repo.capability_runtime_by_session(sid)
        )
        if not selected or selected["owner_actor_id"] != owner:
            return None
        runtime = selected["runtime"] or {}
        spec = runtime.get("tools", {}).get(tool)
        if (
            not spec
            or not spec.get("service_url")
            or not spec.get("connection_id")
            or runtime.get("status") != "applied"
            or runtime.get("turn_id") != turn
            or runtime.get("selection_revision") != selected["revision"]
            or datetime.fromisoformat(runtime["expires_at"]) <= datetime.now(UTC)
        ):
            return None
        await check_runtime_method(
            repo, owner, session, runtime, lock=lock, resource_delegations=delegations
        )
        asset = await repo.capability_asset(owner, spec["connection_id"], lock=lock)
        if (
            asset["kind"] != "connection"
            or asset["status"] != "active"
            or asset["revision"] != spec["revision"]
            or asset["detail"]["url"] != spec["service_url"]
            or spec["tool"] not in asset["detail"]["tools"]
        ):
            return None
        item = await repo.pending_mcp_item(sid, thread, turn, SERVER, tool, args)
        if (
            not item
            or not isinstance(item.get("id"), str)
            or not item["id"].strip()
            or item.get("status") != "inProgress"
            or digest(item["arguments"]) != digest(args)
        ):
            return None
        # Never put the peer's message, raw parameters or persistence suggestions in the prompt.
        return {
            "itemId": item["id"],
            "mcp": {
                "service": asset["name"],
                "account": asset["detail"].get("account_label"),
                "operation": spec["tool"]["name"],
                "arguments_digest": digest(args),
                "scope_id": runtime["scope_id"],
                "tool_key": tool,
                "revision": spec["revision"],
            },
        }
    except (WorkbenchError, ValueError, TypeError, KeyError, RecursionError):
        return None
