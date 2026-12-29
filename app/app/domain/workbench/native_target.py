"""Check native routing fields only. Tool arguments and model text are opaque."""

import re
from typing import Any

from app.domain.workbench.engine_release import CODEX_VERSION


def pinned_runtime(info: object) -> bool:
    """Check protocol compatibility after the endpoint and its lease were selected."""
    agent = info.get("userAgent") if isinstance(info, dict) else None
    return (
        isinstance(agent, str)
        and re.match(rf"^[^\s/]+/{re.escape(CODEX_VERSION)}(?:\s|$)", agent) is not None
    )


def _consistent(values: list[Any]) -> bool:
    found = None
    for value in values:
        if value is None:
            continue
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 128
            or (found and found != value)
        ):
            return False
        found = value
    return True


def thread_id_of(params: dict[str, Any]) -> str | None:
    for path in (
        ("threadId",),
        ("thread", "id"),
        ("turn", "threadId"),
        ("item", "threadId"),
    ):
        cur: Any = params
        for key in path:
            cur = cur.get(key) if isinstance(cur, dict) else None
            if cur is None:
                break
        if isinstance(cur, str):
            return cur
    return None


def target_agrees(
    data: object, *, thread_id: str | None = None, turn_id: str | None = None
) -> bool:
    """Validate echoes. Each caller still requires the protocol's primary IDs."""
    if not isinstance(data, dict):
        return False
    thread = data.get("thread")
    turn = data.get("turn")
    if thread is not None and not isinstance(thread, dict):
        return False
    if turn is not None and not isinstance(turn, dict):
        return False
    threads = [thread_id, (thread or {}).get("id")]
    turns = [turn_id, (turn or {}).get("id")]
    items = (turn or {}).get("items")
    if items is not None and (
        not isinstance(items, list) or any(not isinstance(item, dict) for item in items)
    ):
        return False
    for source in (data, turn, data.get("item"), *(items or ())):
        if source is None:
            continue
        if not isinstance(source, dict):
            return False
        threads.extend((source.get("threadId"), source.get("thread_id")))
        turns.extend((source.get("turnId"), source.get("turn_id")))
    return _consistent(threads) and _consistent(turns)


def thread_agrees(data: object, thread_id: str) -> bool:
    """A resume may include several different turns on this thread."""
    if not target_agrees(data, thread_id=thread_id) or not isinstance(data, dict):
        return False
    thread = data.get("thread")
    if not isinstance(thread, dict) or thread.get("id") != thread_id:
        return False
    turns = thread.get("turns", [])
    return isinstance(turns, list) and all(
        isinstance(turn, dict) and target_agrees({"turn": turn}, thread_id=thread_id)
        for turn in turns
    )


def thread_route_agrees(
    data: dict, *, provider: str, initial_model: str | None = None
) -> bool:
    """The loaded thread selects the provider. A turn may select its own model."""
    thread = data.get("thread")
    if not isinstance(thread, dict) or (
        data.get("modelProvider") != provider or thread.get("modelProvider") != provider
    ):
        return False
    return initial_model is None or (
        data.get("model") == initial_model
        and thread.get("model") in (None, initial_model)
    )
