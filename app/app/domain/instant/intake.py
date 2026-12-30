"""Trusted, local facts about this order. No activity or lookup is started here."""

from dataclasses import dataclass
from typing import Literal, Self

from pydantic import Field, model_validator

from app.domain.method_contract.model import Closed, Key, Port, Version, distinct
from app.domain.method_contract.quality import Semantics
from app.domain.method_contract.values import Value, verify_value
from app.domain.planning.catalog import Catalog
from app.domain.planning.draft import Draft
from app.domain.planning.search import Budget


class Fact(Closed, frozen=True):
    """Authenticated by the application, never accepted directly from model output."""

    commission: Key
    revision: Key
    beneficiary: Key
    receipt: Key
    expires: int = Field(ge=0)
    value: Value


class Pending(Closed, frozen=True):
    reason: Literal["permission", "material", "balance", "unknown", "unavailable"]
    reference: Key


class Order(Closed, frozen=True):
    identity: Key
    revision: Key
    owner: Key
    request: Draft
    facts: tuple[Fact, ...] = Field(default=(), max_length=64)
    pending: tuple[Pending, ...] = Field(default=(), max_length=64)

    @model_validator(mode="after")
    def belongs(self) -> Self:
        d = self.request
        if d.composition != "personal" or not d.outputs:
            raise ValueError("invalid_order")
        distinct(tuple(f.receipt for f in self.facts))
        distinct(tuple(f.value.key for f in self.facts))
        ports = {p.key: p for p in d.inputs}
        for f in self.facts:
            if (
                f.commission != self.identity
                or f.revision != self.revision
                or f.beneficiary != d.author
                or f.value.key not in ports
            ):
                raise ValueError("foreign_order_fact")
            verify_value(ports[f.value.key], f.value, origin=True)
        return self


def _narrow(port: Port, value: Value) -> Port:
    """Keep the values in the order, project only proven constraints on its local ports."""
    if port.batch:
        count = len(value.rows)
        # The contract permits an empty set but never a zero static upper bound.
        # Keep a conservative bound for a known empty batch.
        return port.model_copy(
            update={
                "batch": port.batch.model_copy(
                    update={"minimum": count, "maximum": max(1, count)}
                )
            }
        )
    scalar = port.scalar
    if scalar:
        v = value.rows[0].cells[0].value
        if scalar.kind == "integer" and type(v) is int:
            scalar = scalar.model_copy(update={"floor": v, "ceiling": v})
        elif scalar.choices:
            scalar = scalar.model_copy(update={"choices": (v,)})
        port = port.model_copy(update={"scalar": scalar})
    return port


def specialize(order: Order) -> tuple[Draft, tuple[tuple[str, Version], ...]]:
    d = order.request
    known = {f.value.key: f.value for f in order.facts}
    narrowed = tuple(
        _narrow(p, known[p.key]) if p.key in known else p for p in d.inputs
    )
    fixed = []
    remaining = []
    for rule in d.cases:
        if rule.selector in known:
            value = known[rule.selector].rows[0].cells[0].value
            assert isinstance(value, str)
            fixed.append((rule.output, dict(rule.cases)[value]))
        else:
            remaining.append(rule)
    return d.model_copy(update={"inputs": narrowed, "cases": tuple(remaining)}), tuple(
        fixed
    )


class Direct(Closed, frozen=True):
    method: Version
    registration: Key
    exports: tuple[tuple[Key, Key], ...]
    inputs: tuple[tuple[Key, Key], ...]
    pending: tuple[Key, ...]


@dataclass(frozen=True)
class Scan:
    options: tuple[Direct, ...] = ()
    examined: int = 0
    checks: int = 0
    limited: bool = False


def direct(d: Draft, catalog: Catalog, budget: Budget) -> Scan:
    """Only whole-version direct grants. Never splice two matches into one result."""
    rules = Semantics(catalog.vocabulary, d.purpose)
    grants: dict[Version, set[str]] = {}
    for g in catalog.grants:
        if (
            not g.via
            and g.registration
            and g.applies(d, catalog.checked_at, direct=True)
        ):
            grants.setdefault(g.method, set()).add(g.registration)
    options = []
    # Fixed procedures and user-defined branches require explicit evidence in
    # the composition. Output similarity alone cannot settle them.
    if d.cases or any(item.required for item in d.instructions):
        return Scan()
    examined = checks = 0
    for method in catalog.methods:
        version = method.version
        if (
            version not in grants
            or version in d.excluded
            or method.purpose != d.purpose
            or method.limits.currency != d.limits.currency
        ):
            continue
        if d.ceiling is not None and any(
            not any(r.covers(a) for r in d.ceiling) for a in method.rights
        ):
            continue
        if examined >= min(budget.window, budget.choices):
            return Scan(tuple(options), examined, checks, True)
        examined += 1
        exports = []
        for goal in d.outputs:
            if checks + len(method.outputs) > budget.source_checks:
                return Scan(tuple(options), examined, checks, True)
            checks += len(method.outputs)
            hits = [p.key for p in method.outputs if rules.check(p, goal).direct]
            if len(hits) != 1:
                break
            exports.append((goal.key, hits[0]))
        if len({p for _, p in exports}) != len(d.outputs):
            continue
        if len(grants[version]) != 1:
            raise ValueError("ambiguous_registration")
        supplied = []
        pending = []
        for arg in method.inputs:
            if checks + len(d.inputs) > budget.source_checks:
                return Scan(tuple(options), examined, checks, True)
            checks += len(d.inputs)
            hits = [p.key for p in d.inputs if rules.check(p, arg).direct]
            if len(hits) == 1:
                supplied.append((arg.key, hits[0]))
            else:
                pending.append(arg.key)
        if not {p.key for p in d.inputs} <= {key for _, key in supplied}:
            continue
        options.append(
            Direct(
                method=version,
                registration=next(iter(grants[version])),
                exports=tuple(exports),
                inputs=tuple(supplied),
                pending=tuple(pending),
            )
        )
    return Scan(tuple(options), examined, checks)
