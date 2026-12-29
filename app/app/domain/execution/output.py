"""Per-action structured return instructions derived from the pinned output ports."""

from app.domain.method_contract.model import Closed, Digest, Port, Scalar, Version
from app.domain.method_contract.values import decimal_pattern

from .records import Candidate


def _value(s: Scalar) -> dict[str, object]:
    if s.kind == "integer":
        spec: dict[str, object] = {"type": "integer"}
        if s.floor is not None:
            spec["minimum"] = s.floor
        if s.ceiling is not None:
            spec["maximum"] = s.ceiling
        return spec
    if s.kind == "flag":
        return {"type": "boolean"}
    if s.kind == "decimal":
        assert s.scale is not None
        return {"type": "string", "pattern": "^" + decimal_pattern(s.scale) + "$"}
    if s.kind == "date":
        return {"type": "string", "format": "date"}
    if s.kind == "reference":
        return {"type": "string", "pattern": r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$"}
    return (
        {"type": "string", "enum": list(s.choices)} if s.choices else {"type": "string"}
    )


def _item(p: Port) -> dict[str, object]:
    cells = (
        [{"properties": {"column": {"type": "null"}, "value": _value(p.scalar)}}]
        if p.scalar
        else [
            {
                "required": ["column"],
                "properties": {"column": {"const": c.key}, "value": _value(c.scalar)},
            }
            for c in p.columns
        ]
    )
    row = {
        "properties": {
            "identity": {"type": "string"} if p.batch else {"type": "null"},
            "cells": {
                "minItems": len(cells),
                "maxItems": len(cells),
                "items": {"anyOf": cells},
            },
        },
        "required": ["identity"] if p.batch else [],
    }
    return {
        "properties": {
            "key": {"const": p.key},
            "rows": {
                "minItems": p.batch.minimum if p.batch else 1,
                "maxItems": p.batch.maximum if p.batch else 1,
                "items": row,
            },
            "coverage": {"type": "object"} if p.batch else {"type": "null"},
        },
        "required": ["coverage"] if p.batch else [],
    }


class ReturnRequest(Closed, frozen=True):
    """Only the host uses the action and artifact pins for correlation.

    The return shape conveys no tools, permissions, approval or acceptance.
    Row identities, cross-item coverage, references, and business constraints
    are checked separately even when the provider enforces a schema.
    """

    action: Digest
    artifact: Digest
    method: Version
    fields: tuple[Port, ...]

    def schema_for_step(self) -> dict[str, object]:
        result = Candidate.model_json_schema()
        result["$defs"]["Value"]["anyOf"] = [_item(p) for p in self.fields]
        result["$defs"]["Missing"]["properties"]["key"]["enum"] = [
            p.key for p in self.fields
        ]
        for part in ("values", "missing"):
            result["properties"][part]["maxItems"] = len(self.fields)
        result["anyOf"] = [
            {"required": [part], "properties": {part: {"minItems": 1}}}
            for part in ("values", "missing")
        ]
        return result
