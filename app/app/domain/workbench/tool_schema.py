"""Bounded tool schema validation with document-local references only."""

import json

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from app.domain.workbench.capabilities import CapabilityError


def check_contract_document(document):
    """Limit the saved interface independently of any executable content."""
    raw = json.dumps(document, ensure_ascii=False, allow_nan=False)
    if len(raw.encode()) > 65536:
        raise ValueError("Interface contract exceeds 64 KiB")
    fields = [document]
    while fields:
        value = fields.pop()
        if isinstance(value, str) and "\x00" in value:
            raise ValueError("Interface contract contains NUL")
        if isinstance(value, dict):
            fields.extend(value.keys())
            fields.extend(value.values())
        elif isinstance(value, list):
            fields.extend(value)


def schema_validator(schema, *, program=False):
    # Never allow a JSON Schema resolver to fetch arbitrary network/file resources.
    pending, count = [(schema, 0)], 0
    while pending:
        value, depth = pending.pop()
        count += 1
        if count > 5000 or depth > 32:
            raise CapabilityError("Tool schema exceeds the complexity limit")
        if isinstance(value, dict):
            for key, child in value.items():
                if key == "$id":
                    raise CapabilityError(
                        "Tool schemas cannot change their resolution base"
                    )
                if key in ("$ref", "$dynamicRef"):
                    if program:
                        raise CapabilityError(
                            "Program interfaces cannot use schema references"
                        )
                    if not isinstance(child, str) or not child.startswith("#"):
                        raise CapabilityError(
                            "Only document-local schema references are supported"
                        )
                pending.append((child, depth + 1))
        elif isinstance(value, list):
            pending.extend((child, depth + 1) for child in value)
    try:
        Draft202012Validator.check_schema(schema)
    except (SchemaError, RecursionError) as exc:
        raise CapabilityError("Invalid tool input schema") from exc
    if not program:
        return Draft202012Validator(schema, registry=Registry())
    # A business field named "format" does not declare a validator.
    checker = FormatChecker()
    schemas = [schema]
    while schemas:
        node = schemas.pop()
        if not isinstance(node, dict):
            continue
        if (
            "$schema" in node
            and node["$schema"] != Draft202012Validator.META_SCHEMA["$id"]
        ):
            raise CapabilityError("Program interfaces require JSON Schema 2020-12")
        if "format" in node and node["format"] not in checker.checkers:
            raise CapabilityError("Program interface declares an unsupported format")
        schemas.extend(DRAFT202012.subresources_of(node))
    return Draft202012Validator(schema, registry=Registry(), format_checker=checker)
