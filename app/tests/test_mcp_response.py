"""Transport evidence never substitutes for downstream acceptance."""

import pytest

from app.domain.workbench.capabilities import CapabilityError
from app.infrastructure.workbench.mcp_response import decode_message, result_for


@pytest.mark.parametrize(
    "raw",
    [
        b'{"jsonrpc":"2.0","id":3,"result":{"content":[],"items":{"ok":0,"ok":1}}}',
        b'{"jsonrpc":"2.0","id":3,"result":{"content":[],"bad":NaN}}',
        b'{"jsonrpc":"2.0","id":3,"result":{"content":[],"bad":1e999}}',
        rb'{"jsonrpc":"2.0","id":3,"result":{"content":[],"bad":"\u0000"}}',
        rb'{"jsonrpc":"2.0","id":3,"result":{"content":[],"bad":"\ud800"}}',
        rb'{"jsonrpc":"2.0","id":3,"result":{"content":[],"\u0000":"key"}}',
    ],
)
def test_malformed_or_unrecordable_json_is_not_a_receipt(raw):
    with pytest.raises((ValueError, CapabilityError)):
        decode_message(raw)


@pytest.mark.parametrize(
    "update",
    [
        {"id": True},
        {"id": 1.0},
        {"method": "tools/call"},
        {"error": {"code": -32600, "message": "bad"}},
        {"jsonrpc": "1.0"},
    ],
)
def test_only_a_single_correlated_reply_can_report_success(update):
    import json

    message = {"jsonrpc": "2.0", "id": 1, "result": {"content": []}, **update}
    with pytest.raises(CapabilityError):
        result_for(decode_message(json.dumps(message).encode()), 1, "tools/call")


def test_text_and_empty_content_do_not_need_a_structured_payload():
    for blocks in [[], [{"type": "text", "text": "0"}]]:
        result = {"content": blocks}
        assert result_for({"id": 1, "result": result}, 1, "tools/call") == result
