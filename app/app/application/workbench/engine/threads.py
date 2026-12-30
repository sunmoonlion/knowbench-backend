"""Prepare or reopen one thread without dispatching a user message."""

from dataclasses import dataclass
from typing import Any

from app.application.ports.workbench import AppServerConnection, AppServerError
from app.application.workbench.engine.policy import THREAD_CONFIG, thread_settings
from app.domain.workbench.ai_roles import RoleUnavailable
from app.domain.workbench.capabilities import disabled_mcp_config
from app.domain.workbench.native_target import (
    target_agrees,
    thread_agrees,
    thread_route_agrees,
)
from app.domain.workbench.turn_history import OriginalReply, original_reply


class MissingThread(RuntimeError):
    """Only a confirmed rejection of a resume can mean missing history."""


class HistoryRequired(RuntimeError):
    """A new question has not been sent because previous context is unavailable."""


@dataclass(frozen=True)
class Thread:
    id: str
    model: str | None
    route_matches: bool
    running: str | None


def _thread(result: Any, thread_id: str, provider: str, model: str | None) -> Thread:
    if not thread_agrees(result, thread_id):
        raise RuntimeError("Unexpected thread identity")
    rows = result["thread"].get("turns", [])
    active = [row.get("id") for row in rows if row.get("status") == "inProgress"]
    if len(active) > 1 or (active and not active[0]):
        raise RuntimeError("Ambiguous running turn")
    actual = result.get("model") or result["thread"].get("model")
    matches = thread_route_agrees(result, provider=provider, initial_model=model)
    return Thread(
        thread_id,
        actual if isinstance(actual, str) and actual else None,
        matches,
        active[0] if active else None,
    )


async def open_thread(
    client: AppServerConnection,
    *,
    kind: str,
    directory: str | None,
    environment: str | None,
    approval: str | None,
    model: str | None,
    provider: str,
) -> Thread:
    params = thread_settings(
        kind,
        directory=directory,
        environment_key=environment,
        approval=approval,
        model=model,
    )
    params.update(modelProvider=provider, allowProviderModelFallback=False)
    params["config"].update(disabled_mcp_config())
    try:
        result = await client.request("thread/start", params, timeout=60)
    except AppServerError as exc:
        raise RuntimeError("Thread start rejected") from exc
    row = result.get("thread") if isinstance(result, dict) else None
    thread_id = row.get("id") if isinstance(row, dict) else None
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise RuntimeError("Missing thread identity")
    opened = _thread(result, thread_id, provider, model)
    if not opened.route_matches:
        raise RoleUnavailable()
    if opened.running:
        raise RuntimeError("Unexpected turn on fresh thread")
    return opened


async def resume(client: AppServerConnection, thread_id: str, provider: str) -> Thread:
    try:
        reply = await client.request(
            "thread/resume",
            {"threadId": thread_id, "config": dict(THREAD_CONFIG)},
            timeout=60,
        )
    except AppServerError as exc:
        if (
            exc.method == "thread/resume"
            and exc.error.get("code") in (-32600, -32602)
            and exc.error.get("message")
            in (
                f"no rollout found for thread id {thread_id}",
                f"thread not found: {thread_id}",
            )
        ):
            raise MissingThread("Thread history unavailable") from exc
        raise
    return _thread(reply, thread_id, provider, None)


async def read_original(
    client: AppServerConnection, *, thread_id: str, request_id: str, question: str
) -> OriginalReply | None:
    history = await client.request(
        "thread/read", {"threadId": thread_id, "includeTurns": True}, timeout=4
    )
    return original_reply(
        history, thread_id=thread_id, request_id=request_id, question=question
    )


async def running(
    client: AppServerConnection, thread_id: str, *, control: bool = False
) -> bool | None:
    state = await client.request(
        "thread/read",
        {"threadId": thread_id, "includeTurns": False},
        timeout=30 if control else 10,
    )
    if not thread_agrees(state, thread_id):
        return None
    status = state["thread"].get("status")
    if not isinstance(status, dict):
        return None
    if status.get("type") == "idle":
        return False
    return True if status.get("type") == "active" else None


async def require_idle(
    client: AppServerConnection, thread_id: str, active: dict[str, str]
) -> None:
    if await running(client, thread_id) is not False or thread_id in active:
        raise RuntimeError("cannot change stage tools during an active or unknown turn")


async def _reload(
    client: AppServerConnection,
    thread_id: str,
    provider: str,
    config: dict[str, Any],
    model: str | None = None,
) -> Thread:
    # In-memory threads can ignore configuration changes. Detach an idle
    # thread before reloading the same history with its new selection.
    detached = await client.request(
        "thread/unsubscribe", {"threadId": thread_id}, timeout=10
    )
    if not target_agrees(detached, thread_id=thread_id) or detached.get(
        "status"
    ) not in ("unsubscribed", "notLoaded"):
        raise RuntimeError("Tool subscription could not be released")
    params = {"threadId": thread_id, "config": config}
    if model:
        params["model"] = model
    reply = await client.request("thread/resume", params, timeout=60)
    result = _thread(reply, thread_id, provider, model)
    if result.running:
        raise RuntimeError("Thread became active while changing tools")
    return result


async def select_tools(
    client: AppServerConnection,
    thread_id: str,
    provider: str,
    tools: dict[str, Any],
    *,
    restricted: bool,
    supplied_directory: bool,
) -> Thread:
    config = {**THREAD_CONFIG, **tools}
    if supplied_directory:
        config.update(disabled_mcp_config())
        config.update(disabled_mcp_config("sunmoon_workbench"))
    if restricted:
        config["web_search"] = "disabled"
    return await _reload(client, thread_id, provider, config)


async def inject_note(client: AppServerConnection, thread_id: str, note: str) -> bool:
    try:
        await client.request(
            "thread/inject_items",
            {
                "threadId": thread_id,
                "items": [
                    {
                        "type": "message",
                        "role": "developer",
                        "content": [{"type": "input_text", "text": note}],
                    }
                ],
            },
            timeout=30,
        )
    except AppServerError as exc:
        if exc.error.get("code") == -32601:
            return False
        raise
    return True


async def environment_ready(client: AppServerConnection, environment_id: str) -> bool:
    params = {"environmentId": environment_id}
    info = await client.request("environment/info", params, timeout=10)
    if (
        not isinstance(info, dict)
        or info.get("environmentId", environment_id) != environment_id
    ):
        return False
    status = await client.request("environment/status", params, timeout=5)
    return (
        isinstance(status, dict)
        and status.get("environmentId", environment_id) == environment_id
        and status.get("status") == "ready"
    )


@dataclass(frozen=True)
class Probe:
    loaded: Thread
    features: dict[str, bool]
    disabled: list[str]
    inventory: list[dict[str, Any]]


async def isolate_probe(
    client: AppServerConnection,
    thread_id: str,
    provider: str,
    model: str,
    tools: dict[str, Any],
    active: dict[str, str],
) -> Probe:
    from app.application.workbench.engine.inventory import (
        thread_inventory,
        verify_probe_inventory,
    )
    from app.domain.workbench.formal_model import PROBE_CONFIG, PROBE_SERVER
    from app.domain.workbench.native_target import pinned_runtime

    if not pinned_runtime(getattr(client, "server_info", None)):
        raise RuntimeError("Unverified Codex version for candidate isolation")
    await require_idle(client, thread_id, active)
    features = await client.request("experimentalFeature/list", {}, timeout=10)
    if not isinstance(features, dict) or features.get("nextCursor"):
        raise RuntimeError("Cannot verify model probe startup features")
    rows = features.get("data")
    if not isinstance(rows, list) or not all(
        isinstance(item, dict) and isinstance(item.get("name"), str) for item in rows
    ):
        raise RuntimeError("Invalid model probe features")
    actual = {row["name"]: row.get("enabled") for row in rows}
    if len(rows) != len(actual):
        raise RuntimeError("Ambiguous model probe features")
    required = ("multi_agent", "multi_agent_v2", "goals")
    if any(actual.get(name) is not False for name in required):
        raise RuntimeError("Sandbox startup permits extra autonomous tools")
    configuration = await client.request("config/read", {}, timeout=10)
    config_data = (configuration or {}).get("config")
    if not isinstance(config_data, dict) or not isinstance(
        config_data.get("mcp_servers", {}), dict
    ):
        raise RuntimeError("Cannot verify configured MCP servers")
    servers = set(config_data.get("mcp_servers", {}))
    servers.update(row["name"] for row in await thread_inventory(client, thread_id))
    config = {
        **THREAD_CONFIG,
        **PROBE_CONFIG,
        **{
            f"mcp_servers.{name}.enabled": False
            for name in servers
            if name != PROBE_SERVER
        },
        **tools,
    }
    if "mcp_servers." + PROBE_SERVER not in config:
        raise RuntimeError("No authenticated candidate tool scope")
    loaded = await _reload(client, thread_id, provider, config, model)
    if not loaded.route_matches:
        from app.application.workbench.turn_models import RouteWithheld

        raise RouteWithheld()
    inventory = await thread_inventory(client, thread_id)
    verify_probe_inventory(inventory)
    safe_inventory = [
        {
            "name": row["name"],
            "tools": [
                {"name": tool["name"], "inputSchema": tool.get("inputSchema")}
                for tool in row["tools"].values()
            ],
            "resources": [],
            "resourceTemplates": [],
            "runtimeStatus": row.get("runtimeStatus"),
            "toolsError": row.get("toolsError"),
        }
        for row in inventory
    ]
    return Probe(
        loaded,
        {name: actual[name] for name in required},
        sorted(servers - {PROBE_SERVER}),
        safe_inventory,
    )
