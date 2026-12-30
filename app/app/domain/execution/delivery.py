"""Propagate only the objects warranted by the selected export, one level at a time."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from graphlib import TopologicalSorter

from app.domain.method_contract.model import Binding, MemberRule, Method, Port
from app.domain.method_contract.values import Evidence, Value, project

from .flow import Values, Wait, check_guard
from .provenance import narrow
from .records import Argument, Use

type SeriesMap = dict[tuple[str, str], Series]


@dataclass(frozen=True)
class Exclusion:
    path: str
    receipt: str


@dataclass(frozen=True)
class Series:
    expected: tuple[str, ...]
    coverage: Evidence
    origins: tuple[str, ...]
    items: dict[str, Argument]
    failed: dict[str, Exclusion]
    # The parent can inspect individual returns before the lower layer has
    # accepted the collection. Only that whole verdict unlocks upward roll-up.
    aggregate: tuple[str, ...] | None = ()

    @classmethod
    def split(cls, aggregate: Argument) -> "Series":
        v = aggregate.value
        if not v.coverage:
            raise Wait("missing_coverage")
        parts: dict[str, Argument] = {}
        for row in v.rows:
            if not row.identity or row.identity in parts:
                raise Wait("invalid_identity")
            parts[row.identity] = narrow(aggregate, identity=row.identity).model_copy(
                update={"value": v.model_copy(update={"rows": (row,)})}
            )
        return cls(tuple(parts), v.coverage, aggregate.origins, parts, {})

    @classmethod
    def collected(
        cls,
        output: str,
        collection: Argument,
        group: list[tuple[str, Argument]],
        failed: dict[str, Exclusion],
    ) -> "Series":
        coverage = collection.value.coverage
        if not coverage:
            raise Wait("missing_coverage")
        expected = tuple(row.identity for row in collection.value.rows if row.identity)
        parts: dict[str, Argument] = {}
        for identity, arg in group:
            if "return" not in arg.uses:
                continue
            row = arg.value.rows[0].model_copy(update={"identity": identity})
            parts[identity] = Argument(
                value=Value(key=output, rows=(row,), coverage=coverage),
                origins=(*narrow(collection, identity=identity).origins, *arg.origins),
                uses=arg.uses,
            )
        return cls(expected, coverage, collection.origins, parts, failed)

    def export(
        self, target: str, field: str | None, controls: tuple[str, ...]
    ) -> "Series":
        items = {}
        for identity, arg in self.items.items():
            if "return" not in arg.uses:
                continue
            try:
                v = project(arg.value, target, field)
            except ValueError as exc:
                raise Wait("invalid_projection") from exc
            items[identity] = Argument(
                value=v, origins=(*controls, *arg.origins), uses=arg.uses
            )
        return replace(self, items=items, origins=(*controls, *self.origins))

    def complete(
        self, rule: MemberRule, port: Port, approved: dict[str, Argument]
    ) -> Argument:
        """No missing or unknown item can be excused by a count alone."""
        if self.aggregate is None:
            raise Wait("await_collection_acceptance")
        if not port.batch:
            raise Wait("expected_collection")
        omitted = set(self.expected) - approved.keys()
        if omitted and (not rule.minimum_accepted or omitted != self.failed.keys()):
            raise Wait("incomplete_members")
        if rule.minimum_accepted and len(approved) < rule.minimum_accepted:
            raise Wait("minimum_not_met")
        if not set(port.batch.required_ids) <= approved.keys():
            raise Wait("required_member_missing")
        refs = [*self.origins, *self.aggregate]
        rows = []
        allowed: set[Use] = {"return", "bind", "branch", "deliver"}
        for identity in self.expected:
            if identity in omitted:
                refs.append(self.failed[identity].receipt)
                continue
            arg = approved[identity]
            if "return" not in arg.uses:
                raise Wait("member_use_denied")
            rows.extend(arg.value.rows)
            refs.extend(arg.origins)
            allowed.intersection_update(arg.uses)
        return Argument(
            value=Value(key=port.key, rows=tuple(rows), coverage=self.coverage),
            origins=tuple(dict.fromkeys(refs)),
            uses=tuple(sorted(allowed)),
        )


def exported_members(
    series: SeriesMap, path: str, available: Values, b: Binding
) -> Series | None:
    controls = []
    selected = []
    for route in b.routes:
        if route.when:
            result = check_guard(available, route.when)
            controls.extend(result.origins)
            if not result.selected():
                continue
        selected.append(route)
    if len(selected) != 1:
        raise Wait("ambiguous_projection")
    source = selected[0].source
    found = series.get((f"{path}/{source.step}", source.port))
    if found is None:
        return None
    return found.export(b.target, source.field, tuple(controls))


def review_outputs(
    method: Method,
    path: str,
    outputs: dict[str, Argument],
    grouped: dict[str, Series],
    *,
    assess: Callable[[Port, Value, tuple[str, ...], str | None], Argument | None],
    published: SeriesMap,
    waiting: dict[str, str],
    exclusions: dict[str, Exclusion],
) -> dict[str, Argument]:
    """Only a reviewed parent export can cross the method boundary."""
    checks = {c.output: c for c in method.checks}
    ports = {port.key: port for port in method.outputs}
    passed: dict[str, Argument] = {}
    sets: dict[str, Series] = {}
    for key in TopologicalSorter(
        {c.output: c.requires for c in method.checks}
    ).static_order():
        check = checks[key]
        port = ports[key]
        at = f"{path}:{key}"
        if any(
            k not in passed or "return" not in passed[k].uses for k in check.requires
        ):
            waiting[at] = "joint_acceptance"
            continue
        common = tuple(origin for k in check.requires for origin in passed[k].origins)
        whole = outputs.get(key)
        if check.members:
            try:
                group = grouped.get(key)
                if group is None:
                    if whole is None:
                        continue
                    group = Series.split(whole)
                accepted = {}
                for identity, item in group.items.items():
                    approved = assess(
                        port, item.value, (*item.origins, *common), identity
                    )
                    if approved:
                        accepted[identity] = approved
                sets[key] = replace(group, items=accepted)
                whole = group.complete(check.members, port, accepted)
            except Wait as exc:
                waiting[at] = exc.why
                continue
        if whole is None:
            continue
        approved = assess(port, whole.value, (*whole.origins, *common), None)
        if approved:
            passed[key] = approved
            if key in sets:
                for excluded in sets[key].failed.values():
                    exclusions[excluded.path] = excluded
    complete = len(passed) == len(ports)
    for key, series in sets.items():
        check = checks[key]
        assert check.members
        if not check.members.early and key not in passed:
            continue
        if check.independent or all(other in passed for other in ports if other != key):
            whole = passed.get(key)
            proof = whole.origins if whole and "return" in whole.uses else None
            published[path, key] = replace(series, aggregate=proof)
    return {k: v for k, v in passed.items() if complete or checks[k].independent}
