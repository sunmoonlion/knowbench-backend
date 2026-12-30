"""Synthetic multi-object commissions for delivery and change tests."""

from commission_example import (
    admitted,
    candidate,
    start,
    success,
    supply,
    value,
    verify,
    version,
)

from app.domain.method_contract.model import (
    Batch,
    Binding,
    Call,
    Check,
    Limits,
    MemberRule,
    Method,
    Route,
    Source,
)
from app.domain.method_contract.values import Cell, Evidence, Row, Value


def fleet(*, minimum=None, early=True, required=(), nested=False):
    d = admitted()
    leaf = d.methods[0].model_copy(update={"approvals": ()})
    batch = Batch(identity="device", minimum=1, maximum=3, required_ids=required)
    orders = leaf.inputs[0].model_copy(update={"batch": batch})
    counts = leaf.outputs[0].model_copy(update={"batch": batch})
    methods = [leaf]
    for name in ("sub", "fleet") if nested else ("fleet",):
        child = methods[0]
        parent = Method(
            version=version(name),
            purpose="audit",
            inputs=(orders,),
            outputs=(counts,),
            rights=leaf.rights,
            checks=(
                Check(
                    output="count",
                    rule=version(name + ".total"),
                    members=MemberRule(
                        rule=version(name + ".line"),
                        early=early,
                        minimum_accepted=minimum,
                    ),
                ),
            ),
            calls=(
                Call(
                    key="read",
                    method=child.version,
                    each="order" if child == leaf else None,
                    inputs=(
                        Binding(
                            target="order", routes=(Route(source=Source(port="order")),)
                        ),
                    ),
                ),
            ),
            exports=(
                Binding(
                    target="count",
                    routes=(Route(source=Source(step="read", port="count")),),
                ),
            ),
            limits=Limits(currency="CNY", cost=60),
        )
        methods.insert(0, parent)
    return d.model_copy(update={"root": methods[0].version, "methods": tuple(methods)})


def roster(*ids):
    return Value(
        key="order",
        rows=tuple(Row(identity=k, cells=(Cell(value=7),)) for k in ids),
        coverage=Evidence(kind="all", source=version("roster"), location="list"),
    )


def begin(*ids, **policy):
    e, j, a = start(fleet(**policy))
    return e, supply(e, j, a, roster(*ids)), a


def send(e, j, a, identity, outcome="successful"):
    inv = next(
        inv
        for inv in e.inspect(j, a, 1).ready.values()
        if inv.path.endswith(f"[{identity}]")
    )
    j, dispatch = e.dispatch(j, inv.fingerprint(), a, 1, expected=j.revision)
    assert dispatch
    r = success(inv)
    if outcome != "successful":
        r = r.model_copy(
            update={
                "outcome": outcome,
                "artifact": None,
                "charge": None if outcome == "unknown" else 1,
            }
        )
    j = e.record(j, r, expected=j.revision)
    if outcome == "successful":
        j = candidate(e, j, r, value("count", 1))
    return j


def approved(e, j, a):
    for _ in range(12):
        view = e.inspect(j, a, 1)
        if not view.checks:
            return j, view
        j = verify(e, j, a, next(iter(view.checks)))
    raise AssertionError("verification did not converge")
