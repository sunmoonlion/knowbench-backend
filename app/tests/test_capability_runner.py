"""A repeated command must not rotate an active turn's capability credentials."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.workbench.runner import Runner, SandboxLink
from app.domain.workbench.projects import ExecutionScene


def fixture_link(runner: SimpleNamespace, sandbox: dict):
    return SandboxLink(cast(Runner, runner), sandbox)


@pytest.mark.parametrize(
    ("state", "remembered_active"),
    [
        ({"thread": {"status": {"type": "active"}}}, False),
        ({"thread": {"status": {"type": "notLoaded"}}}, False),
        ({"thread": {"status": {"type": "idle"}}}, True),
        ({"thread": {}}, False),
    ],
)
async def test_busy_or_unknown_thread_preserves_current_scope(
    state, remembered_active, monkeypatch
):
    factory = Mock()

    @asynccontextmanager
    async def stores():
        yield SimpleNamespace(
            get_session_by_thread=AsyncMock(
                return_value={"id": "session", "owner_actor_id": "owner"}
            ),
            capability_context_exists=AsyncMock(return_value=True),
        )

    runner = SimpleNamespace(capabilities=factory, stores=stores)
    link = fixture_link(runner, {"id": "sandbox-fixture"})
    client = SimpleNamespace(request=AsyncMock(return_value=state))
    monkeypatch.setattr(link, "ensure_connected", AsyncMock(return_value=client))
    link.capability_scopes["thread-fixture"] = "existing-scope"
    link.capability_config["thread-fixture"] = {"existing": "config"}
    if remembered_active:
        link.active_turns["thread-fixture"] = "in-progress-turn"

    with pytest.raises(RuntimeError, match="active or unknown"):
        await link.prepare_capabilities(
            "thread-fixture", scene=ExecutionScene.CONVERSATION
        )

    factory.assert_not_called()
    assert link.capability_scopes["thread-fixture"] == "existing-scope"
    assert link.capability_config["thread-fixture"] == {"existing": "config"}
    client.request.assert_awaited_once_with(
        "thread/read",
        {"threadId": "thread-fixture", "includeTurns": False},
        timeout=10,
    )


async def test_empty_conversation_does_not_read_thread_or_prepare_scope(monkeypatch):
    factory = Mock()

    @asynccontextmanager
    async def stores():
        yield SimpleNamespace(
            get_session_by_thread=AsyncMock(
                return_value={"id": "session", "owner_actor_id": "owner"}
            ),
            capability_context_exists=AsyncMock(return_value=False),
        )

    link = fixture_link(
        SimpleNamespace(capabilities=factory, stores=stores), {"id": "sandbox"}
    )
    connect = AsyncMock(
        side_effect=AssertionError("No capability protocol work needed")
    )
    monkeypatch.setattr(link, "ensure_connected", connect)
    assert (
        await link.prepare_capabilities("thread", scene=ExecutionScene.CONVERSATION)
        == []
    )
    connect.assert_not_called()
    factory.assert_not_called()


async def test_old_revocation_cannot_interrupt_a_replacement_attempt():
    attempt = AsyncMock(side_effect=AssertionError("must not inspect an old attempt"))

    @asynccontextmanager
    async def stores():
        yield SimpleNamespace(
            get_task=AsyncMock(return_value={"active_attempt_id": "replacement"}),
            get_attempt=attempt,
        )

    link = fixture_link(
        SimpleNamespace(stores=stores, capabilities=None), {"id": "sandbox"}
    )
    assert await link.method_capability_state(("task", "revoked-attempt")) == (
        False,
        False,
    )
    attempt.assert_not_called()


@pytest.mark.parametrize("status", ["active", "notLoaded", "unknown", None])
async def test_paginated_or_unknown_thread_never_confirms_stop(status, monkeypatch):
    link = fixture_link(SimpleNamespace(), {"id": "sandbox"})
    thread = {"id": "thread", "turns": []}
    if status is not None:
        thread["status"] = {"type": status}
    client = SimpleNamespace(request=AsyncMock(return_value={"thread": thread}))
    monkeypatch.setattr(link, "ensure_connected", AsyncMock(return_value=client))
    monkeypatch.setattr(link, "remember_model", Mock())
    assert await link.stop_and_confirm("thread", 0.001) == (None, False)
    assert any(c.args[0] == "thread/read" for c in client.request.await_args_list)
    assert not any(
        c.args[0] == "turn/interrupt" for c in client.request.await_args_list
    )


@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"thread": {}},
        {"thread": {"id": "thread", "turns": []}},
        {"thread": {"id": "other", "status": {"type": "idle"}}},
    ],
)
async def test_missing_turn_and_unknown_read_are_not_terminal(reply, monkeypatch):
    link = fixture_link(SimpleNamespace(), {"id": "sandbox"})
    client = SimpleNamespace(request=AsyncMock(return_value=reply))
    monkeypatch.setattr(link, "ensure_connected", AsyncMock(return_value=client))
    assert await link.turn_running("thread", "turn") is None


@pytest.mark.parametrize(
    "last,turn_id,thread_id,known",
    [
        (
            {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0},
            "turn",
            "thread",
            True,
        ),
        ({}, "turn", "thread", False),
        (
            {"inputTokens": "0", "outputTokens": 0, "totalTokens": 0},
            "turn",
            "thread",
            False,
        ),
        (
            {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0},
            "other",
            "thread",
            False,
        ),
        (
            {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0},
            "turn",
            "other",
            False,
        ),
    ],
)
async def test_only_explicit_exact_turn_zero_usage_is_known(
    last, turn_id, thread_id, known
):
    link = fixture_link(SimpleNamespace(), {"id": "sandbox"})
    waiter = {"thread_id": "thread", "reported": False}
    link.turn_waiters["thread", "turn"] = waiter
    await link.priced(
        "thread/tokenUsage/updated",
        {
            "threadId": thread_id,
            "turnId": turn_id,
            "tokenUsage": {"last": last},
        },
        history=[],
    )
    assert waiter["reported"] is known


@pytest.mark.parametrize("idle_before", [False, True])
async def test_finished_turn_interrupt_error_still_requires_idle_metadata(
    idle_before, monkeypatch
):
    link = fixture_link(SimpleNamespace(), {"id": "sandbox"})
    reads = 0

    async def request(method, params, **kwargs):
        nonlocal reads
        if method == "turn/interrupt":
            raise RuntimeError("turn already finished")
        if method == "thread/read":
            reads += 1
        status = "idle" if idle_before or reads > 1 else "active"
        return {"thread": {"id": "thread", "turns": [], "status": {"type": status}}}

    client = SimpleNamespace(request=AsyncMock(side_effect=request))
    monkeypatch.setattr(link, "ensure_connected", AsyncMock(return_value=client))
    monkeypatch.setattr(link, "remember_model", Mock())
    assert await link.stop_and_confirm("thread", 0.01, turn_id="persisted") == (
        "persisted",
        True,
    )
    interrupts = [
        c for c in client.request.await_args_list if c.args[0] == "turn/interrupt"
    ]
    assert len(interrupts) == (0 if idle_before else 1)
    assert reads == (1 if idle_before else 2)


@pytest.mark.parametrize(
    "outcome", ["bound", "binding_failed", "turn_replaced", "aborted"]
)
async def test_native_input_cannot_open_until_its_own_attempt_is_bound(
    outcome, monkeypatch
):
    link = fixture_link(SimpleNamespace(), {"id": "sandbox"})
    client = AsyncMock()
    link.client = client
    opened = AsyncMock()
    monkeypatch.setattr(link, "_on_user_input", opened)
    bound = asyncio.get_running_loop().create_future()
    link.turn_waiters["thread", "turn"] = {
        "thread_id": "thread",
        "attempt_bound": bound,
    }
    link.active_turns["thread"] = "turn"
    params = {"turnId": "turn", "threadId": "thread"}

    request = asyncio.create_task(
        link.on_server_request(1, "item/tool/requestUserInput", params)
    )
    await asyncio.sleep(0)  # Run the handler up to its first suspension.
    opened.assert_not_awaited()
    assert not request.done()
    if outcome == "aborted":
        link._forget_turn("thread", "turn")
    else:
        if outcome == "turn_replaced":
            link.active_turns["thread"] = "next-turn"
        bound.set_result(outcome != "binding_failed")
    await asyncio.wait_for(request, 1)
    if outcome == "bound":
        opened.assert_awaited_once_with(1, params)
    else:
        opened.assert_not_awaited()
        client.respond_error.assert_awaited_once()


async def test_same_number_on_another_thread_does_not_release_native_input(monkeypatch):
    link = fixture_link(SimpleNamespace(), {"id": "sandbox"})
    link.client = AsyncMock()
    opened = AsyncMock()
    monkeypatch.setattr(link, "_on_user_input", opened)
    method = "item/tool/requestUserInput"
    loop = asyncio.get_running_loop()
    for thread in ("a", "b"):
        link.turn_waiters[thread, "1"] = {
            "thread_id": thread,
            "attempt_bound": loop.create_future(),
        }
        link.active_turns[thread] = "1"
    params = {"threadId": "a", "turnId": "1"}
    pending = asyncio.create_task(link.on_server_request(1, method, params))
    link._forget_turn("b", "1")
    await asyncio.sleep(0)
    assert not pending.done()
    for i, other in enumerate(
        ({"threadId": "a", "turnId": "old"}, {"turnId": "1"}), start=2
    ):
        await link.on_server_request(i, method, other)
    assert link.client.respond_error.await_count == 2
    opened.assert_not_awaited()
    link.turn_waiters["a", "1"]["attempt_bound"].set_result(True)
    await asyncio.wait_for(pending, 1)
    opened.assert_awaited_once_with(1, params)


async def test_early_completion_only_closes_the_original_capability_scope():
    repo = AsyncMock()

    @asynccontextmanager
    async def stores():
        yield repo

    repo.transaction = stores
    repo.get_session_by_thread.side_effect = lambda t, **kw: {
        "id": t,
        "thread_id": t,
        "owner_actor_id": "owner",
        "sandbox_id": "sandbox",
        "agent_target": "knowbench.default",
    }
    link = fixture_link(
        SimpleNamespace(
            stores=stores,
            model_families={},
            capabilities=Mock(),
            publisher=SimpleNamespace(session_channel=Mock(), publish=AsyncMock()),
        ),
        {"id": "sandbox", "owner_actor_id": "owner"},
    )
    link.threads.update({"a": "a", "b": "b"})
    await link.on_notification(
        "turn/completed",
        {"threadId": "a", "turn": {"id": "1", "status": "interrupted"}},
    )
    repo.capability_runtime_event.reset_mock()
    await link.record_capability_turn("b", "1", "scope-b")
    repo.capability_runtime_event.assert_awaited_once_with(
        "b", "scope-b", "1", started=True, inventory={"thread_id": "b", "names": None}
    )
    await link.record_capability_turn("a", "1", "scope-a")
    assert repo.capability_runtime_event.await_count == 3
    repo.capability_runtime_event.assert_awaited_with(
        "a", "scope-a", "1", started=False, aborted=True
    )
    assert not link.capability_finished
