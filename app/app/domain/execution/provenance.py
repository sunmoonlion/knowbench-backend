"""Track the exact external cells consumed, including controls and list membership."""

from collections.abc import Iterator
from dataclasses import dataclass

from app.domain.method_contract.values import Value

from .records import Argument, Input, Slice

type Coordinate = tuple[str | None, str | None, bool]


@dataclass(frozen=True)
class Observation:
    """Tied to the originally supplied version until this observation changes."""

    part: Slice
    value: tuple[object, ...]


def _observations(v: Value) -> Iterator[tuple[Coordinate, tuple[object, ...]]]:
    if v.coverage is not None:
        yield (None, None, True), (v.coverage, tuple(row.identity for row in v.rows))
    for row in v.rows:
        for cell in row.cells:
            yield (
                (row.identity, cell.column, False),
                (v.coverage, row.evidence, row.tags, cell),
            )


def read_inputs(history: tuple[Input, ...]) -> dict[str, Argument]:
    latest: dict[str, Value] = {}
    observations: dict[str, dict[Coordinate, Observation]] = {}
    for item in history:
        v = item.value
        source = item.fingerprint()
        previous = observations.get(v.key, {})
        parts: dict[Coordinate, Observation] = {}
        for coordinate, evidence in _observations(v):
            old = previous.get(coordinate)
            if old and old.value == evidence:
                parts[coordinate] = old
                continue
            row, field, roster = coordinate
            witness = Slice(origin=source, object_id=row, column=field, roster=roster)
            parts[coordinate] = Observation(witness, evidence)
        observations[v.key] = parts
        latest[v.key] = v
    result = {}
    for key, v in latest.items():
        # The receipt of a sibling's correction cannot rewrite this cell's history.
        # Use the slice of the original input as the proof, never its bare value.
        slices = tuple(
            x.part.model_copy(update={"origin": x.part.fingerprint()})
            for x in observations[key].values()
        )
        result[key] = Argument(
            value=v,
            origins=tuple(s.origin for s in slices),
            uses=("bind", "branch"),
            slices=slices,
        )
    return result


def narrow(
    arg: Argument, *, field: str | None = None, identity: str | None = None
) -> Argument:
    """A projection narrows only its data, never its authorization or control facts."""
    if not arg.slices or (field is None and identity is None):
        return arg
    kept = []
    excluded = set()
    for s in arg.slices:
        if (
            identity is not None and (s.roster or s.object_id not in {identity, None})
        ) or (field is not None and s.column not in {field, None}):
            excluded.add(s.origin)
            continue
        kept.append(
            s.model_copy(
                update={
                    "object_id": None if identity else s.object_id,
                    "column": None if field else s.column,
                }
            )
        )
    excluded.difference_update(s.origin for s in kept)
    return arg.model_copy(
        update={
            "origins": tuple(d for d in arg.origins if d not in excluded),
            "slices": tuple(kept),
        }
    )
