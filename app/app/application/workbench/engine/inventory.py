"""Read an exact thread's complete managed tool list, with bounded paging."""

from typing import Any

from app.application.ports.workbench import AppServerConnection
from app.domain.workbench.native_target import target_agrees


async def thread_inventory(
    client: AppServerConnection, thread_id: str, *, tools_only: bool = False
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cursor = None
    servers: set[str] = set()
    seen: set[str] = set()
    if not thread_id:
        raise ValueError("Missing inventory target")
    for _ in range(4 if tools_only else 8):
        params: dict[str, Any] = {"threadId": thread_id, "limit": 100}
        if tools_only:
            params["detail"] = "toolsAndAuthOnly"
        if cursor:
            params["cursor"] = cursor
        reply = await client.request("mcpServerStatus/list", params, timeout=10)
        if (
            not isinstance(reply, dict)
            or not target_agrees(reply, thread_id=thread_id)
            or not isinstance(reply.get("data"), list)
            or len(reply["data"]) > 100
        ):
            raise RuntimeError("Thread tool inventory is unavailable")
        for row in reply["data"]:
            name = row.get("name") if isinstance(row, dict) else None
            if (
                not isinstance(name, str)
                or not name.strip()
                or name in servers
                or not target_agrees(row, thread_id=thread_id)
            ):
                raise RuntimeError("Ambiguous tool server")
            servers.add(name)
            rows.append(row)
        cursor = reply.get("nextCursor")
        if cursor is None:
            return rows
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            break
        seen.add(cursor)
    raise RuntimeError("Thread tool inventory is incomplete")


def verify_probe_inventory(rows: list[dict[str, Any]]) -> None:
    from app.domain.workbench.formal_model import PROBE_SERVER, PROBE_TOOL

    found = False
    for server in rows:
        if not isinstance(server, dict) or not isinstance(server.get("name"), str):
            raise RuntimeError("Invalid candidate tool inventory")
        tools = server.get("tools")
        if not isinstance(tools, dict):
            raise RuntimeError("Unverified tool inventory")
        if server["name"] != PROBE_SERVER:
            if tools or server.get("resources") or server.get("resourceTemplates"):
                raise RuntimeError("Another MCP server remains enabled")
            continue
        if (
            found
            or server.get("toolsError")
            or server.get("runtimeStatus") not in (None, "connected")
        ):
            raise RuntimeError("Candidate tool server is not ready")
        found = True
        if (
            len(tools) != 1
            or any(
                not isinstance(tool, dict) or tool.get("name") != PROBE_TOOL
                for tool in tools.values()
            )
            or server.get("resources")
            or server.get("resourceTemplates")
        ):
            raise RuntimeError("Candidate tool scope was not isolated")
    if not found:
        raise RuntimeError("Candidate tool is not mounted")
