"""Correlate upstream RPC replies before interpreting the tool outcome."""

from typing import Any

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.json_document import parse_document


def decode_message(raw: bytes | bytearray) -> dict[str, Any]:
    message = parse_document(raw.decode("utf-8"))
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        raise CapabilityError("MCP returned an invalid message")
    return message


def result_for(
    reply: dict[str, Any] | None, sequence: int, method: str
) -> dict[str, Any]:
    if (
        reply is None
        or "method" in reply
        or type(reply.get("id")) is not int
        or reply["id"] != sequence
    ):
        raise CapabilityError("MCP returned an invalid response")
    if "error" in reply:
        error = reply["error"]
        if (
            "result" in reply
            or not isinstance(error, dict)
            or type(error.get("code")) is not int
            or not isinstance(error.get("message"), str)
        ):
            raise CapabilityError("MCP returned an invalid error")
        # An explicit correlated refusal is different from a broken reply.
        return {"isError": True, "content": [], "error": error}
    result = reply.get("result")
    if not isinstance(result, dict):
        raise CapabilityError("MCP returned an invalid result")
    if method == "tools/call":
        _check_call(result)
    return result


def _check_call(result: dict[str, Any]) -> None:
    # Structured content is optional. Business acceptance belongs to the
    # consumer, after the protocol has supplied a usable receipt.
    content = result.get("content")
    if (
        not isinstance(content, list)
        or not isinstance(result.get("isError", False), bool)
        or not isinstance(result.get("structuredContent", {}), dict)
    ):
        raise CapabilityError("MCP returned an invalid tool result")
    for block in content:
        if (
            not isinstance(block, dict)
            or not isinstance(block.get("type"), str)
            or not block["type"].strip()
            or (block["type"] == "text" and not isinstance(block.get("text"), str))
        ):
            raise CapabilityError("MCP returned an invalid content block")
