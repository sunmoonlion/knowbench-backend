"""Recover only a complete original text reply from the pinned native thread."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.domain.workbench.native_target import target_agrees


@dataclass(frozen=True)
class OriginalReply:
    turn_id: str
    message_id: str
    user_item_id: str
    text: str
    reasoning_ids: frozenset[str] = frozenset()


def reasoning_id(item: dict) -> str | None:
    """Only native reasoning metadata can sit between the question and reply."""
    key = item.get("id")
    if (
        item.get("type") != "reasoning"
        or not isinstance(key, str)
        or not key.strip()
        or item.get("clientId") is not None
        or item.get("delivery") is not None
    ):
        return None
    for name in ("summary", "content"):
        parts = item.get(name)
        if not isinstance(parts, list) or not all(
            isinstance(part, str) for part in parts
        ):
            return None
    return key


def original_reply(
    result: Any, *, thread_id: str, request_id: str, question: str
) -> OriginalReply | None:
    """Never match by content, order, thread defaults, item id or timestamps."""
    if not thread_id or not request_id or not question:
        return None
    thread = result.get("thread") if isinstance(result, dict) else None
    if (
        not isinstance(thread, dict)
        or thread.get("id") != thread_id
        or not target_agrees(result, thread_id=thread_id)
    ):
        return None
    turns = thread.get("turns")
    if not isinstance(turns, list):
        return None
    seen = set()
    match = None
    for turn in turns:
        if not isinstance(turn, dict) or turn.get("itemsView") != "full":
            return None
        tid = turn.get("id")
        if not isinstance(tid, str) or not tid or tid in seen:
            return None
        seen.add(tid)
        items = turn.get("items")
        if not isinstance(items, list) or not all(
            isinstance(item, dict) for item in items
        ):
            return None
        if not any(item.get("clientId") == request_id for item in items):
            continue
        if (
            match is not None
            or turn.get("rootTurnId") != tid
            or turn.get("status") != "completed"
            or turn.get("error") is not None
            or turn.get("threadId", thread_id) != thread_id
            or not target_agrees({"turn": turn}, thread_id=thread_id, turn_id=tid)
            or len(items) < 2
        ):
            return None
        user, *middle, answer = items
        if (
            user.get("type") != "userMessage"
            or user.get("clientId") != request_id
            or user.get("content")
            != [{"type": "text", "text": question, "text_elements": []}]
            or answer.get("type") != "agentMessage"
            or answer.get("clientId") is not None
            or answer.get("phase") not in (None, "final_answer")
            or answer.get("delivery") is not None
        ):
            return None
        uid, mid, text = user.get("id"), answer.get("id"), answer.get("text")
        if (
            not isinstance(uid, str)
            or not uid
            or not isinstance(mid, str)
            or not mid
            or uid == mid
            or not isinstance(text, str)
            or not text.strip()
        ):
            return None
        # A thinking model can emit multiple reasoning items. Never replay
        # their contents, a tool operation or a second user/assistant message.
        reasoning = set()
        for item in middle:
            key = reasoning_id(item)
            if key is None or key in (uid, mid) or key in reasoning:
                return None
            reasoning.add(key)
        match = OriginalReply(tid, mid, uid, text, frozenset(reasoning))
    return match
