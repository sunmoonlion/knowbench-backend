"""One JSON Schema document with separate roots and shared, disambiguated definitions."""

import json
from typing import Any, get_args

from fastapi.routing import APIRoute
from pydantic.json_schema import models_json_schema

from scripts.capability_models import MODELS


def _roots(annotation: Any) -> set[str]:
    if annotation in MODELS:
        return {annotation.__name__}
    return {name for child in get_args(annotation) for name in _roots(child)}


def _operations() -> dict[str, dict[str, list[str]]]:
    """Index the declared body and response roots covered by this lock only."""
    from app.interfaces.endpoints.capability_routes import router

    result = {}
    for route in router.routes:
        if not isinstance(route, APIRoute):
            continue
        inputs = {
            name
            for param in route.dependant.body_params
            for name in _roots(param.field_info.annotation)
        }
        outputs = _roots(route.response_model)
        if inputs or outputs:
            for method in sorted(route.methods):
                key = f"{method} {route.path}"
                if key in result:
                    raise ValueError(f"Repeated operation {key}")
                result[key] = {"request": sorted(inputs), "response": sorted(outputs)}
    if not result:
        raise ValueError("No capability operations found")
    return dict(sorted(result.items()))


def bundle() -> dict[str, Any]:
    roots, schema = models_json_schema([(m, "validation") for m in MODELS])
    models = {m.__name__: roots[m, "validation"] for m in MODELS}
    if len(models) != len(MODELS):
        raise ValueError("Repeated capability root name")
    return {
        "operations": _operations(),
        "models": dict(sorted(models.items())),
        "$defs": schema["$defs"],
    }


def _depends_on(value: Any, definitions: dict[str, Any], visited: set[str]) -> None:
    if isinstance(value, dict):
        for item in value.values():
            _depends_on(item, definitions, visited)
    elif isinstance(value, list):
        for item in value:
            _depends_on(item, definitions, visited)
    elif isinstance(value, str) and value.startswith("#/$defs/"):
        name = value.removeprefix("#/$defs/")
        if name not in visited:
            visited.add(name)
            _depends_on(definitions[name], definitions, visited)


def _consumers(document: dict[str, Any]) -> dict[str, set[str]]:
    dependencies = {}
    for model, root in document["models"].items():
        visited: set[str] = set()
        _depends_on(root, document["$defs"], visited)
        dependencies[model] = visited
    used: dict[str, set[str]] = {}
    for operation, sides in document["operations"].items():
        for side, names in sides.items():
            for model in names:
                for name in dependencies[model]:
                    used.setdefault(name, set()).add(f"{operation} ({side} {model})")
    return used


def _value(value: Any) -> str:
    # JSON keeps e.g. a boolean default distinct from the integer 1.
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _fields(path: str, before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    changes: list[str] = []
    for key in sorted(before.keys() | after.keys()):
        label = f"{path}.{key}"
        if key not in before:
            changes.append("+ " + label)
        elif key not in after:
            changes.append("- " + label)
        else:
            changes.extend(_difference(label, before[key], after[key]))
    return changes


def _difference(path: str, before: Any, after: Any) -> list[str]:
    if isinstance(before, dict) and isinstance(after, dict):
        return _fields(path, before, after)
    if isinstance(before, list) and isinstance(after, list):
        if path.endswith(".required") and all(
            isinstance(v, str) for v in before + after
        ):
            added = sorted(set(after) - set(before))
            removed = sorted(set(before) - set(after))
            if added or removed:
                return [f"+ {path}.{name}" for name in added] + [
                    f"- {path}.{name}" for name in removed
                ]
        changes = []
        for i in range(max(len(before), len(after))):
            label = f"{path}[{i}]"
            if i >= len(before):
                changes.append(f"+ {label} {_value(after[i])}")
            elif i >= len(after):
                changes.append(f"- {label} {_value(before[i])}")
            else:
                changes.extend(_difference(label, before[i], after[i]))
        return changes
    old, new = _value(before), _value(after)
    return [] if old == new else [f"~ {path}  {old} -> {new}"]


def review(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Report shared fields once and include consumers on both sides of removal."""
    changes = _fields("operations", before["operations"], after["operations"])
    changes.extend(_fields("models", before["models"], after["models"]))
    left, right = _consumers(before), _consumers(after)
    for name in sorted(before["$defs"].keys() | after["$defs"].keys()):
        old, new = before["$defs"].get(name), after["$defs"].get(name)
        if old is None or new is None:
            changes.append(("+ " if old is None else "- ") + name)
        else:
            fields = _fields(name, old, new)
            if not fields:
                continue
            changes.extend(fields)
        changes.extend(
            "  " + op for op in sorted(left.get(name, set()) | right.get(name, set()))
        )
    return changes
