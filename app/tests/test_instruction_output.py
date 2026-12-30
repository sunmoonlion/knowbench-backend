import pytest

from app.application.workbench.engine.instructions import (
    InstructionOutputError,
    instruction_output,
)


def test_parts_make_one_complete_object():
    assert instruction_output(['{"result":{"s', 'tatus":"已核对"}}']) == {
        "result": {"status": "已核对"}
    }


@pytest.mark.parametrize(
    ("parts", "code"),
    [
        ([], "instruction_final_missing"),
        (["null"], "instruction_output_not_object"),
        (['{"row":{"status":1,', '"status":2}}'], "instruction_final_invalid_json"),
        (['{"x":1e999}'], "instruction_final_invalid_json"),
        (['{"x":NaN}'], "instruction_final_invalid_json"),
        (['{"x":"' + "x" * 64000 + '"}'], "instruction_final_invalid_json"),
        (["{}", "{}"], "instruction_final_invalid_json"),
        (["作者私有资料", "{}"], "instruction_final_invalid_json"),
        (["{}", None], "instruction_final_invalid"),
    ],
)
def test_invalid_final_returns_only_a_bounded_code(parts, code):
    with pytest.raises(InstructionOutputError) as exc:
        instruction_output(parts)
    assert str(exc.value) == code


@pytest.mark.parametrize(
    "fault",
    [
        "page",
        "turn",
        "item",
        "incomplete",
        "malformed",
        "partial",
        "error",
        "root",
        "phase",
        None,
    ],
)
async def test_recovery_checks_all_explicit_instruction_targets(fault):
    from app.application.workbench.engine.instructions import read_instruction_turn
    from app.domain.workbench.capabilities import CapabilityError

    item = {"type": "agentMessage", "text": '{"answer":"original"}'}
    turn = {"id": "one", "status": "completed", "itemsView": "full", "items": [item]}
    turn["items"].insert(
        0,
        {
            "type": "agentMessage",
            "phase": "partial_answer",
            "text": '{"answer":"incomplete"}',
        },
    )
    if fault == "partial":
        turn["items"].pop()
    if fault == "error":
        turn["error"] = {"message": "not completed"}
    if fault == "root":
        turn["rootTurnId"] = "other"
    if fault == "phase":
        item["phase"] = []
    page = {"data": [turn]}
    if fault == "incomplete":
        page = {"data": [], "nextCursor": "more"}
    if fault == "malformed":
        page = {"data": {}}
    if fault == "page":
        page["threadId"] = "replaced"
    if fault == "turn":
        turn["threadId"] = "different"
    if fault == "item":
        item["turnId"] = "old"
    requests = []

    class Client:
        async def connect(self):
            pass

        async def close(self):
            pass

        async def request(self, method, params, **kwargs):
            requests.append(method)
            assert params["threadId"] == "current"
            return page

    answer = read_instruction_turn(
        lambda *args, **kwargs: Client(),
        {"ip": "127.0.0.1", "app_server_token": "fixture"},
        "current",
        "one",
    )
    if fault:
        with pytest.raises(CapabilityError):
            await answer
    else:
        assert await answer == {"answer": "original"}
    assert requests == ["thread/turns/list"]


@pytest.mark.parametrize(
    "case",
    [
        "start",
        "missing",
        "provider",
        "network",
        "reused",
        "cwd",
        "temporary",
        "turn",
        "notification",
        "nested",
        "absent",
        "invalid_phase",
        "partial_only",
        None,
    ],
)
async def test_instruction_worker_cannot_change_a_captured_target(case):
    from unittest.mock import AsyncMock

    from app.application.workbench.engine.instructions import run_instruction_turn
    from app.domain.workbench.capabilities import CapabilityError

    take, bind, reject = AsyncMock(return_value=True), AsyncMock(), AsyncMock()
    calls = []

    class Worker:
        def __init__(self, *args, on_notification, **kwargs):
            self.notice = on_notification

        async def connect(self):
            pass

        async def close(self):
            pass

        async def request(self, method, params, *, on_result=None):
            calls.append(method)
            if method == "thread/start":
                if case == "missing":
                    return {"thread": {}}
                return {
                    **params,
                    "thread": {
                        "id": "expected",
                        "modelProvider": "other"
                        if case == "provider"
                        else "instruction",
                        "turns": [{"id": "earlier"}] if case == "reused" else [],
                        "ephemeral": case == "temporary",
                        "cwd": "/" if case == "cwd" else "/tmp",
                    },
                    "threadId": "other" if case == "start" else "expected",
                    "sandbox": {"type": "readOnly", "networkAccess": case == "network"},
                }
            assert params["threadId"] == "expected"
            on_result(
                {
                    "turn": {
                        "id": "one",
                        "threadId": "other" if case == "turn" else "expected",
                    }
                }
            )
            item = {"type": "agentMessage", "id": "answer", "text": '{"answer":"only"}'}
            partial = dict(item, phase="partial_answer", id="middle")
            await self.notice(
                "item/completed",
                {"threadId": "expected", "turnId": "one", "item": partial},
            )
            if case == "invalid_phase":
                item["phase"] = {}
            if case == "nested":
                item["turnId"] = "foreign"
            await self.notice(
                "turn/completed",
                {
                    "threadId": "expected",
                    "turnId": "foreign" if case == "notification" else "one",
                    "turn": None
                    if case == "absent"
                    else {
                        "id": "one",
                        "status": "completed",
                        "items": [partial]
                        if case == "partial_only"
                        else [partial, item],
                    },
                },
            )

    outcome = run_instruction_turn(
        Worker,
        {"ip": "127.0.0.1", "app_server_token": "fixture"},
        "test",
        {"input": {}, "output_schema": {}},
        take_thread=take,
        bind_turn=bind,
        reject=reject,
    )
    if case == "partial_only":
        with pytest.raises(InstructionOutputError, match="instruction_final_missing"):
            await outcome
        bind.assert_awaited_once_with("one")
    elif case:
        with pytest.raises(CapabilityError):
            await outcome
        bind.assert_not_awaited()
    else:
        assert await outcome == {"answer": "only"}
        bind.assert_awaited_once_with("one")
    if case in ("notification", "nested", "absent", "invalid_phase"):
        reject.assert_awaited_once_with("expected")
    assert calls == ["thread/start"] + (
        []
        if case
        in {"start", "missing", "provider", "network", "reused", "cwd", "temporary"}
        else ["turn/start"]
    )
