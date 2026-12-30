"""Value flow from accepted products only. No inference or provider requests."""

from dataclasses import dataclass

from app.domain.method_contract.conditions import Decision, compare
from app.domain.method_contract.model import Binding, Guard, Port, Source
from app.domain.method_contract.values import Cell, Row, Value, project, verify_value

from .provenance import narrow
from .records import Argument, Slice, Use


@dataclass(frozen=True)
class Wait(Exception):
    why: str


type Values = dict[tuple[str | None, str], Argument]


def take(available: Values, s: Source, use: Use, target: str) -> Argument:
    arg = available.get((s.step, s.port))
    if not arg:
        raise Wait("missing_source")
    if use not in arg.uses:
        raise Wait("use_denied")
    try:
        value = project(arg.value, target, s.field)
    except ValueError as exc:
        raise Wait("source_shape") from exc
    return narrow(arg, field=s.field).model_copy(update={"value": value})


@dataclass(frozen=True)
class GuardCheck:
    decision: Decision
    origins: tuple[str, ...] = ()

    def selected(self) -> bool:
        if self.decision.state in ("pending", "invalid"):
            raise Wait(self.decision.reason)
        return self.decision.state == "met"


def check_guard(available: Values, g: Guard) -> GuardCheck:
    try:
        arg = take(available, g.fact, "branch", g.fact.port)
    except Wait as exc:
        # Neither a value nor its provenance is usable when permission is absent.
        return GuardCheck(
            Decision("pending" if exc.why == "missing_source" else "invalid", exc.why)
        )
    rows = arg.value.rows
    if len(rows) != 1 or len(rows[0].cells) != 1:
        return GuardCheck(Decision("invalid", "invalid_decision"), arg.origins)
    return GuardCheck(compare(rows[0].cells[0].value, "eq", g.equals), arg.origins)


def bind(
    available: Values, b: Binding, p: Port, use: Use, *, each: bool = False
) -> Argument:
    selected: list[tuple[str | None, Argument]] = []
    origins: list[str] = []
    for r in b.routes:
        if r.when:
            check = check_guard(available, r.when)
            origins.extend(check.origins)
            if not check.selected():
                continue
        selected.append((r.column, take(available, r.source, use, b.target)))
    if not selected:
        raise Wait("no_route")
    control = set(origins)
    slices = []
    for column, arg in selected:
        origins.extend(arg.origins)
        if column:
            slices.extend(
                Slice(origin=ref, column=column)
                for ref in arg.origins
                if ref not in control
            )
        else:
            slices.extend(s for s in arg.slices if s.origin not in control)
    if selected[0][0] is None:
        if len(selected) != 1:
            raise Wait("ambiguous_route")
        value = selected[0][1].value
    else:
        cells = []
        for key, arg in selected:
            row = arg.value.rows[0]
            cells.append(
                Cell(
                    column=key,
                    value=row.cells[0].value,
                    tags=row.tags,
                    evidence=row.evidence,
                )
            )
        value = Value(key=b.target, rows=(Row(cells=tuple(cells)),))
    if not each:
        try:
            verify_value(p, value)
        except ValueError as exc:
            raise Wait("invalid_binding") from exc
    permitted: tuple[Use, ...] = tuple(
        u for u in selected[0][1].uses if all(u in a.uses for _, a in selected)
    )
    return Argument(
        value=value,
        origins=tuple(dict.fromkeys(origins)),
        uses=permitted,
        slices=tuple(slices),
    )


def one(arg: Argument, row: Row, port: Port) -> Argument:
    value = Value(key=arg.value.key, rows=(row.model_copy(update={"identity": None}),))
    try:
        verify_value(port, value)
    except ValueError as exc:
        raise Wait("invalid_item") from exc
    return narrow(arg, identity=row.identity).model_copy(update={"value": value})


def collect(
    output: str, collection: Argument, items: list[tuple[str, Argument]]
) -> Argument:
    rows = []
    refs = list(collection.origins)
    slices = [s.model_copy(update={"column": None}) for s in collection.slices]
    allowed: set[Use] = {"bind", "branch", "return", "deliver"}
    for identity, child in items:
        rows.append(child.value.rows[0].model_copy(update={"identity": identity}))
        refs.extend(child.origins)
        slices.extend(Slice(origin=ref, object_id=identity) for ref in child.origins)
        allowed.intersection_update(child.uses)
    value = Value(key=output, rows=tuple(rows), coverage=collection.value.coverage)
    return Argument(
        value=value,
        origins=tuple(refs),
        uses=tuple(sorted(allowed)),
        slices=tuple(slices),
    )
