"""Exercise protocol ordering without mounting a second execution path."""

from unittest.mock import AsyncMock

import pytest

from app.application.ports.workbench import AppServerError
from app.application.workbench.engine import threads, turns
from app.application.workbench.engine.inventory import thread_inventory
from app.application.workbench.engine.policy import TurnAccess
from app.application.workbench.runner import SandboxLink


async def test_user_native_request_can_follow_ack_before_started():
    link = SandboxLink(AsyncMock(), {"id": "host"})
    client = link.client = AsyncMock()

    async def receive(method, params, *, on_result, **kwargs):
        assert method == "turn/start"
        assert params["clientUserMessageId"] == "business"
        on_result({"turn": {"id": "native"}})
        assert link.active_turns == {"thread": "native"}
        link.track_turn(
            "turn/completed", {"threadId": "thread", "turn": {"id": "native"}}
        )

    client.request.side_effect = receive
    actual = await turns.submit(
        client,
        "thread",
        turns.Submission("message", TurnAccess(), [], "business"),
        lambda t: link.associate_user_start(client, "thread", t),
    )
    assert actual == {"id": "native"}
    link.associate_user_start(client, "thread", "native")
    link.client = AsyncMock()
    link.associate_user_start(client, "thread", "late")
    assert not link.active_turns


@pytest.mark.parametrize(
    "reply",
    [
        {"turn": {"id": "t", "threadId": "other"}},
        {"turn": {"id": "t", "items": [{"turnId": "other"}]}},
        {"turn": {"id": " "}},
        {"turn": {"id": "t"}, "turnId": "other"},
        None,
    ],
)
async def test_unbound_ack_never_claims_a_turn(reply):
    associated = []
    client = AsyncMock()

    async def receive(*args, on_result, **kw):
        if reply is not None:
            on_result(reply)
        return {"turn": {"id": "some-other-response"}}

    client.request.side_effect = receive
    assert (
        await turns.submit(
            client,
            "thread",
            turns.Submission("hello", TurnAccess(), [], "user"),
            associated.append,
        )
        is None
    )
    assert not associated and client.request.await_count == 1


async def test_ambiguous_resume_cannot_be_construed_as_missing_history():
    client = AsyncMock()
    client.request.side_effect = AppServerError(
        "thread/resume", {"code": -32600, "message": "thread not found: other"}
    )
    with pytest.raises(AppServerError):
        await threads.resume(client, "thread", "p")
    client.request.side_effect = None
    client.request.return_value = {
        "thread": {"id": "other", "modelProvider": "p"},
        "modelProvider": "p",
    }
    with pytest.raises(RuntimeError, match="identity"):
        await threads.resume(client, "thread", "p")


async def test_delayed_steer_never_targets_next_turn():
    link = SandboxLink(AsyncMock(), {"id": "host"})
    client = link.client = AsyncMock()
    link.active_turns["t"] = "next"
    await link._steer(client, "t", "prior", "message")
    client.request.assert_not_called()
    await link._steer(client, "t", "next", "message")
    assert client.request.await_args.args[1]["expectedTurnId"] == "next"


@pytest.mark.parametrize(
    "final",
    [
        {"threadId": "wrong", "data": []},
        {"data": [{"name": "first"}]},
        {"data": [{"name": "second", "threadId": "other"}]},
        {"data": [], "nextCursor": "page"},
    ],
)
async def test_ambiguous_or_truncated_inventory_is_not_proof(final):
    client = AsyncMock()
    client.request.side_effect = [
        {"data": [{"name": "first"}], "nextCursor": "page"},
        final,
    ]
    with pytest.raises(RuntimeError):
        await thread_inventory(client, "thread")
