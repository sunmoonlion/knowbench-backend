"""The client id is distinct from the turn id and both item ids."""

from copy import deepcopy

import pytest

from app.domain.workbench.turn_history import OriginalReply, original_reply


def record(key: str, turn: str):
    return {
        "id": turn,
        "rootTurnId": turn,
        "itemsView": "full",
        "status": "completed",
        "items": [
            {
                "type": "userMessage",
                "clientId": key,
                "id": "u" + turn,
                "content": [{"type": "text", "text": "same", "text_elements": []}],
            },
            {
                "type": "agentMessage",
                "id": "a" + turn,
                "text": "answer " + turn,
                "delivery": None,
            },
        ],
    }


def lookup(*turns):
    return original_reply(
        {"thread": {"id": "one", "turns": list(turns)}},
        thread_id="one",
        request_id="key",
        question="same",
    )


def test_equal_text_does_not_mix_orders():
    other = record("other", "2")
    first = record("key", "1")
    expected = OriginalReply("1", "a1", "u1", "answer 1")
    assert lookup(other, first) == lookup(first, other) == expected
    assert lookup(other) is None
    assert lookup(first, record("key", "3")) is None
    assert lookup(first, record("other", "1")) is None
    result = {"thread": {"id": "wrong", "turns": [first]}}
    assert (
        original_reply(result, thread_id="one", request_id="key", question="same")
        is None
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "inProgress"},
        {"status": "interrupted"},
        {"status": "failed"},
        {"error": {"message": "partial"}},
        {"rootTurnId": "2"},
        {"threadId": "other"},
        {"turnId": "other"},
        {"itemsView": "summary"},
        {"id": None},
        {"items": []},
    ],
)
def test_ambiguous_or_incomplete_history_is_not_a_receipt(changes):
    assert lookup({**record("key", "1"), **changes}) is None


def test_no_recovery_of_external_operations_or_private_intermediate_items():
    base = record("key", "1")
    for extra in ("fileChange", "commandExecution", "mcpToolCall", "userMessage"):
        turn = deepcopy(base)
        turn["items"].insert(1, {"type": extra, "id": "tool"})
        assert lookup(turn) is None
    for i, changes in (
        (0, {"clientId": None, "id": "key"}),
        (0, {"threadId": "other"}),
        (1, {"turnId": "other"}),
        (0, {"content": [{"type": "text", "text": "different", "text_elements": []}]}),
        (1, {"id": "u1"}),
        (1, {"text": "  "}),
        (1, {"phase": "commentary"}),
        (1, {"delivery": "internal"}),
    ):
        turn = deepcopy(base)
        turn["items"][i].update(changes)
        assert lookup(turn) is None


def test_history_reply_cannot_disagree_with_the_requested_thread():
    data = {"threadId": "two", "thread": {"id": "one", "turns": [record("key", "1")]}}
    assert (
        original_reply(data, thread_id="one", request_id="key", question="same") is None
    )


def reasoning(key="r"):
    return {
        "type": "reasoning",
        "id": key,
        "summary": ["private summary"],
        "content": ["private reasoning"],
    }


def test_original_text_after_reasoning_keeps_only_ids_for_matching():
    turn = record("key", "1")
    turn["items"][1:1] = [reasoning(), reasoning("s")]
    reply = lookup(turn)
    assert reply and reply.text == "answer 1"
    assert reply.reasoning_ids == frozenset({"r", "s"})
    assert "private" not in repr(reply)
    turn["items"].insert(2, {"type": "fileChange", "id": "file"})
    assert lookup(turn) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"id": None},
        {"id": " "},
        {"id": "u1"},
        {"id": "a1"},
        {"id": "other"},
        {"clientId": "key"},
        {"clientId": "neighbour"},
        {"turnId": "other"},
        {"threadId": "other"},
        {"type": "mcpToolCall"},
        {"type": "agentMessage"},
        {"delivery": "internal"},
        {"summary": "wrong"},
        {"content": [{"type": "fileChange"}]},
    ],
)
def test_ambiguous_intermediate_item_is_not_a_receipt(changes):
    turn = record("key", "1")
    turn["items"][1:1] = [reasoning("other"), {**reasoning(), **changes}]
    assert lookup(turn) is None


@pytest.mark.parametrize("index", [0, 2])
def test_reasoning_must_be_between_question_and_final_answer(index):
    turn = record("key", "1")
    turn["items"].insert(index, reasoning())
    assert lookup(turn) is None
