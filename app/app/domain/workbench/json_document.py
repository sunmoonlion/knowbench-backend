"""Unambiguous JSON for program interfaces, Agent outputs and upstream receipts."""

import json
import math
from typing import Any


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


def _number(literal: str) -> float:
    value = float(literal)
    if not math.isfinite(value):
        raise ValueError("Non-finite JSON number")
    return value


def _check_strings(value: object) -> None:
    # JSON escapes can decode to strings that cannot be stored in a UTF-8
    # receipt. Reject the whole document before interpreting success.
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("Null character in JSON string")
        value.encode("utf-8")
    elif isinstance(value, list):
        for item in value:
            _check_strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_strings(key)
            _check_strings(item)


def parse_document(text: str) -> Any:
    value = json.loads(
        text, object_pairs_hook=_object, parse_constant=_number, parse_float=_number
    )
    _check_strings(value)
    return value
