"""Owner-visible account evidence for one acknowledged conversation turn."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import tool_key
from app.domain.workbench.skill_dependencies import SkillOperations


def _current(runtime: dict[str, Any], revision: int) -> bool:
    if runtime.get("selection_revision") != revision or not runtime.get("gateway_hash"):
        return False
    try:
        return datetime.fromisoformat(runtime["expires_at"]) > datetime.now(UTC)
    except (KeyError, TypeError, ValueError):
        return False


def _state(
    runtime: dict[str, Any],
    observed: list[str] | None,
    key: str,
    spec: dict[str, Any],
    reviewed: SkillOperations,
    current: bool,
) -> Literal["available", "closed", "blocked", "missing", "unverified"]:
    if observed is None:
        return "unverified"
    if key not in observed:
        return "missing"
    if runtime["status"] == "completed":
        return "closed"
    policy = reviewed.policies.get(key)
    if (
        not current
        or not policy
        or policy.policy_digest != spec.get("operation_digest")
    ):
        return "blocked"
    asset, tool = reviewed.by_tool[key]
    if (
        asset["id"] != spec["connection_id"]
        or asset["revision"] != spec["revision"]
        or asset["detail"]["url"] != spec.get("service_url")
        or tool != spec["tool"]
    ):
        return "blocked"
    return "available"


async def turn_operations(
    repo: WorkbenchStore,
    owner: str,
    session: dict[str, Any],
    selection: dict[str, Any],
    reviewed: SkillOperations,
) -> dict[str, Any] | None:
    """Inventory is recorded at start. Never transfer names to another account or turn."""
    runtime = selection["runtime"]
    turn = runtime.get("turn_id")
    if (
        not turn
        or runtime.get("status") not in ("applied", "completed")
        or runtime.get("method")
        or runtime.get("formal_probe")
        or session.get("kind") not in ("chat", "work")
        or session.get("wheel") != "user"
        or session.get("active_task_id")
    ):
        return None
    thread = session.get("thread_id")
    mounted = runtime.get("mounted") or {}
    verified_thread = thread if thread and mounted.get("thread_id") == thread else None
    observed = mounted.get("names") if verified_thread else None
    if not isinstance(observed, list) or not all(isinstance(n, str) for n in observed):
        observed = None
    measured = runtime.get("load")
    result: dict[str, Any] = {
        "turn_id": turn,
        "operations": [],
        "load": {
            "candidates": measured["candidates"],
            "declarations": measured["loaded"],
            "declaration_bytes": measured["bytes"],
            "search_only": bool(runtime.get("discovery")),
            "searches": len(runtime.get("searches", {})),
        }
        if measured
        else None,
    }
    records = None
    current = _current(runtime, selection["revision"])
    for key, spec in runtime.get("tools", {}).items():
        connection = spec.get("connection_id")
        if (
            not connection
            or spec.get("execution_kind")
            or connection != spec.get("source_asset_id")
        ):
            continue
        name = spec["tool"]["name"]
        if key != tool_key(connection, name):
            continue
        if records is None and verified_thread and runtime.get("token_hash"):
            entries = await repo.turn_operation_records(
                owner, str(session["id"]), verified_thread, turn, runtime["token_hash"]
            )
            records = {
                (str(r["connection_id"]), r["revision"], r["name"]): r for r in entries
            }
        record = (records or {}).get((connection, str(spec["revision"]), name), {})
        result["operations"].append(
            {
                "connection_id": connection,
                "revision": spec["revision"],
                "name": name,
                "state": _state(runtime, observed, key, spec, reviewed, current),
                "records": record.get("records", 0) if records is not None else None,
                "latest": str(record["latest"]) if record else None,
            }
        )
    return result
