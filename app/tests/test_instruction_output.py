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
        (["{}", "{}"], "instruction_final_invalid_json"),
        (["作者私有资料", "{}"], "instruction_final_invalid_json"),
        (["{}", None], "instruction_final_invalid"),
    ],
)
def test_invalid_final_returns_only_a_bounded_code(parts, code):
    with pytest.raises(InstructionOutputError) as exc:
        instruction_output(parts)
    assert str(exc.value) == code


@pytest.mark.parametrize("fault", ["page", "turn", "item", None])
async def test_recovery_checks_all_explicit_instruction_targets(fault):
    from app.application.workbench.engine.instructions import read_instruction_turn
    from app.domain.workbench.capabilities import CapabilityError

    item = {"type": "agentMessage", "text": '{"answer":"original"}'}
    turn = {"id": "one", "status": "completed", "itemsView": "full", "items": [item]}
    page = {"data": [turn]}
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


@pytest.mark.parametrize("case", ["start", "turn", "notification", "nested", None])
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
                return {
                    **params,
                    "thread": {"id": "expected"},
                    "threadId": "other" if case == "start" else "expected",
                    "sandbox": {"type": "readOnly"},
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
            if case == "nested":
                item["turnId"] = "foreign"
            await self.notice(
                "turn/completed",
                {
                    "threadId": "expected",
                    "turnId": "foreign" if case == "notification" else "one",
                    "turn": {"id": "one", "status": "completed", "items": [item]},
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
    if case:
        with pytest.raises(CapabilityError):
            await outcome
        bind.assert_not_awaited()
    else:
        assert await outcome == {"answer": "only"}
        bind.assert_awaited_once_with("one")
    if case in ("notification", "nested"):
        reject.assert_awaited_once_with("expected")
    assert calls == ["thread/start"] + ([] if case == "start" else ["turn/start"])
