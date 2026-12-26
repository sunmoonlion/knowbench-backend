import asyncio
from unittest.mock import AsyncMock

import pytest
from test_workbench_ledger_db import db as db
from test_workbench_runner_db import FakeAppServer, _close, _started

from app.application.workbench import native_requests
from app.infrastructure.workbench.repository import WorkbenchRepository


@pytest.mark.parametrize(
    "method,conflict",
    [
        ("turn/completed", {"turn": {"id": "foreign", "status": "completed"}}),
        (
            "turn/completed",
            {"turn": {"id": "one", "threadId": "unrelated", "status": "completed"}},
        ),
        ("turn/started", {"thread": {"id": "unrelated"}, "turn": {"id": "one"}}),
        (
            "item/completed",
            {
                "item": {
                    "threadId": "unrelated",
                    "id": "copy",
                    "type": "agentMessage",
                    "text": "hidden reply",
                }
            },
        ),
        (
            "item/completed",
            {
                "item": {
                    "turnId": "foreign",
                    "id": "copy",
                    "type": "agentMessage",
                    "text": "hidden reply",
                }
            },
        ),
        ("thread/tokenUsage/updated", {"thread_id": "unrelated"}),
        ("item/permissions/requestApproval", {"turn": {"id": "foreign"}}),
    ],
)
async def test_mixed_native_target_never_closes_or_charges_an_active_turn(
    db, method, conflict, monkeypatch
):
    host = FakeAppServer()
    await host.start()
    runner, sb, sid, thread = await _started(db, host)
    link = runner.links[sb]
    key = (thread, "one")
    future = asyncio.get_running_loop().create_future()
    try:
        data = {"threadId": thread, "turnId": "one", **conflict}
        waiter = {
            "thread_id": thread,
            "future": future,
            "files": [],
            "text": "",
            "reported": False,
        }
        if method != "turn/started":
            link.active_turns[thread] = "one"
            link.turn_waiters[key] = waiter
        if method == "thread/tokenUsage/updated":
            data["tokenUsage"] = host.meter.report(thread, 1000)
        if method == "item/permissions/requestApproval":
            reject = AsyncMock()
            prompt = AsyncMock()
            monkeypatch.setattr(link.client, "respond_error", reject)
            monkeypatch.setattr(native_requests, "permissions", prompt)
            await link.on_server_request("mixed", method, data)
            prompt.assert_not_awaited()
            reject.assert_awaited_once()
        else:
            await link.on_notification(method, data)
        assert not future.done() and not waiter["reported"] and not waiter["text"]
        assert link.active_turns.get(thread) == (
            None if method == "turn/started" else "one"
        )
        assert key not in link.turn_usage and key not in link.capability_finished
        async with db() as s:
            repo = WorkbenchRepository(s)
            assert not await repo.list_record_events(session_id=sid, types=(method,))
            records = await repo.list_events(session_id=sid)
            assert [
                e["payload"] for e in records if e["type"] == "turn/identity_conflict"
            ] == [{}]
            assert "hidden reply" not in str(records) and "foreign" not in str(records)
    finally:
        link.turn_waiters.pop(key, None)
        if not future.done():
            future.cancel()
        await _close(runner)
        await host.close()


def test_resume_checks_the_thread_across_distinct_turns_without_reading_tool_arguments():
    from app.domain.workbench.native_target import thread_agrees

    item = {
        "type": "mcpToolCall",
        "id": "tool",
        "arguments": {"threadId": "other", "turnId": "unrelated"},
    }
    opened = {"id": "first", "threadId": "owner", "items": [item]}
    resumed = {
        "thread": {
            "id": "owner",
            "turns": [opened, {"id": "second", "threadId": "owner"}],
        }
    }
    assert thread_agrees(resumed, "owner")
    assert not thread_agrees({**resumed, "threadId": "peer"}, "owner")
    item["threadId"] = "peer"
    assert not thread_agrees(resumed, "owner")
    item["threadId"] = "owner"
    item["turnId"] = "second"
    assert not thread_agrees(resumed, "owner")
    opened["items"] = [None]
    assert not thread_agrees(resumed, "owner")
