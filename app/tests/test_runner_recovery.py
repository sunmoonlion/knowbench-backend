"""Check lease bookkeeping on rollback and answer provenance on link loss."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, create_autospec

from app.application.ports.workbench import EventPublisher
from app.application.workbench.runner import Runner, SandboxLink


async def test_rolled_back_takeover_is_repeated_on_retry():
    repo = AsyncMock()
    repo.renew_leases.return_value = []
    repo.acquire_leases.return_value = ["sandbox"]
    repo.claim_commands.side_effect = [
        RuntimeError("queue temporarily unavailable"),
        [],
    ]
    commits = []

    @asynccontextmanager
    async def transaction():
        yield
        commits.append(True)

    @asynccontextmanager
    async def stores():
        yield repo

    repo.transaction = transaction
    runner = Runner(stores, connector=None, publisher=None, runner_id="local")
    observed = []
    runner._take_over = AsyncMock(return_value=[("session", {"kind": "expired"})])

    async def publish(events):
        assert commits == [True]
        observed.extend(events)

    runner._publish_expirations = publish
    runner._reconcile = AsyncMock(return_value=[])
    try:
        await runner.run_once()
    except RuntimeError as exc:
        assert str(exc) == "queue temporarily unavailable"
    assert commits == [] and observed == []
    await runner.run_once()
    assert commits == [True]
    assert runner._take_over.await_count == 2 and observed == [
        ("session", {"kind": "expired"})
    ]


async def test_lost_link_records_disconnect():
    runner = Runner(None, connector=None, publisher=None, runner_id="local")
    link = SandboxLink(runner, {"id": "sandbox"})
    runner.links["sandbox"] = link
    waiting = asyncio.create_task(link._wait_answer("question", timeout=1))
    await asyncio.sleep(0)
    await runner._drop_link("sandbox", "lease changed")
    assert await waiting == ({"decision": "decline"}, "connection_lost")


async def test_usage_retry_after_failed_append():
    repo = AsyncMock()
    repo.append_event.side_effect = [RuntimeError("write failed"), {}, {}]

    @asynccontextmanager
    async def stores():
        yield repo

    repo.transaction = stores
    link = SandboxLink(
        Runner(
            stores,
            connector=None,
            publisher=create_autospec(EventPublisher, instance=True),
            runner_id="local",
        ),
        {"id": "sandbox", "owner_actor_id": "owner"},
    )
    repo.get_session_by_thread.return_value = {
        "id": "session",
        "thread_id": "thread",
        "sandbox_id": "sandbox",
        "agent_target": "knowbench.default",
        "owner_actor_id": "owner",
    }
    link.threads["thread"] = "session"
    link.models["thread"] = "kimi-k3"
    repo.usage_history.return_value = []
    report = {
        "threadId": "thread",
        "turnId": "turn",
        "tokenUsage": {"last": {"inputTokens": 41}, "total": {"inputTokens": 41}},
    }
    try:
        await link.on_notification("thread/tokenUsage/updated", report)
    except RuntimeError as exc:
        assert str(exc) == "write failed"
    await link.on_notification("thread/tokenUsage/updated", report)
    assert repo.append_event.await_count == 2
    repo.usage_history.return_value = [
        {
            "turn_id": "turn",
            "report": report["tokenUsage"],
            "call_tokens": repo.append_event.await_args.kwargs["payload"]["cost"][
                "call_tokens"
            ],
        }
    ]
    await link.on_notification("thread/tokenUsage/updated", report)
    assert repo.append_event.await_count == 2
    assert link.turn_usage["thread", "turn"].input == 41

    # An unbound usage notice is not evidence for the active successor.
    link.active_turns["thread"] = "successor"
    await link.on_notification(
        "thread/tokenUsage/updated",
        {
            "threadId": "thread",
            "tokenUsage": {"last": {"inputTokens": 3}, "total": {"inputTokens": 44}},
        },
    )
    assert repo.append_event.await_count == 3
    assert repo.append_event.await_args.kwargs["payload"].get("turnId") is None
    assert ("thread", "successor") not in link.turn_usage
    assert (
        repo.append_event.await_args.kwargs["payload"]["cost"]["call_tokens"]["input"]
        == 3
    )


async def test_transient_mode_note_error_allows_retry():
    from app.application.ports.workbench import AppServerError
    from app.application.workbench.runner import TurnPlan

    link = SandboxLink(None, {"id": "sandbox"})
    client = AsyncMock()
    client.request.side_effect = [
        AppServerError("thread/inject_items", {"message": "transient"}),
        {},
    ]
    link.ensure_connected = AsyncMock(return_value=client)
    plan = TurnPlan(mode="chat", facts="fixture")
    await link.announce("thread", plan)
    await link.announce("thread", plan)
    assert client.request.await_count == 2


async def test_interrupted_socket_never_replays_the_turn_request():
    import pytest
    import websockets

    from app.infrastructure.workbench.app_server_client import AppServerClient

    client = AppServerClient(
        "ws://test", "test", on_notification=AsyncMock(), on_server_request=AsyncMock()
    )
    client._ws = AsyncMock()
    client._ws.send.side_effect = websockets.ConnectionClosed(None, None)
    client.server_info = {"userAgent": "test"}
    client.closed.clear()
    with pytest.raises(ConnectionError, match="unconfirmed"):
        await client.request(
            "turn/interrupt", {"threadId": "original", "turnId": "one"}
        )
    client._ws.send.assert_awaited_once()
    assert not client._pending


async def test_malformed_error_completes_pending_request():
    from unittest.mock import MagicMock

    import pytest

    from app.infrastructure.workbench.app_server_client import (
        AppServerClient,
        AppServerError,
    )

    client = AppServerClient(
        "ws://test", "test", on_notification=AsyncMock(), on_server_request=AsyncMock()
    )
    pending = asyncio.get_running_loop().create_future()
    client._pending[1] = ("test", pending, None)
    client._ws = MagicMock()
    client._ws.__aiter__.return_value = ['{"id":1,"error":"invalid"}']
    await client._read_loop()
    assert pending.done()
    with pytest.raises(AppServerError, match="Malformed"):
        pending.result()


async def test_native_answer_can_arrive_before_opened_notification_returns():
    runner = Runner(None, connector=None, publisher=None, runner_id="r")
    link = SandboxLink(runner, {"id": "sandbox"})
    link.active_turns["thread"] = "new"

    async def open_question(**kwargs):
        assert link._waits_open.get("thread") == 1
        link._forget_turn("thread", "old")
        assert link.resolve_approval("request", {"decision": "accept"})
        return {"interaction_id": "question"}

    link._open_ask = open_question
    from app.domain.workbench.models import InteractionPrompt

    opened, answer = await link._ask_and_wait(
        "request",
        "thread",
        "new",
        session={"id": "session"},
        prompt=InteractionPrompt(title="step", question="approve?"),
    )
    assert opened["interaction_id"] == "question" and answer == (
        {"decision": "accept"},
        "user",
    )
    assert not link.pending_approvals and not link.pending_threads
    assert not link._waits_open.get("thread")


async def test_failed_native_publish_releases_the_wait_clock():
    import pytest

    from app.domain.workbench.models import InteractionPrompt

    runner = Runner(None, connector=None, publisher=None, runner_id="r")
    link = SandboxLink(runner, {"id": "sandbox"})
    link._open_ask = AsyncMock(side_effect=RuntimeError("publish failed"))
    with pytest.raises(RuntimeError, match="publish failed"):
        await link._ask_and_wait(
            "question",
            "thread",
            "turn",
            session={"id": "session"},
            prompt=InteractionPrompt(title="step", question="approve?"),
        )
    assert not link._waits_open.get("thread") and not link.pending_threads
    assert not link.pending_approvals and not link.pending_bindings
