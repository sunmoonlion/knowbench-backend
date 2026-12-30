"""Isolated fixture host. Domain answers are supplied by independent sample rules."""

import sys

from commission_example import candidate, start, success, supply, value, verify, version

from app.domain.execution.engine import Refused
from app.domain.execution.records import (
    Approval,
    Citation,
    Control,
    Delivery,
    Invocation,
    Signoff,
)
from app.domain.method_contract.model import Definition
from app.domain.method_contract.values import Evidence, Row, Value
from app.domain.method_contract.wire import decode


def answer(inv: Invocation, inputs: dict[str, tuple[int, int]]) -> Value:
    args = {x.value.key: x.value for x in inv.arguments}
    name = inv.method.method
    if name in ("thermometer", "anemometer"):
        assert args["site"] == value("site", "station")
        return (
            value("wind", "NW")
            if name == "anemometer"
            else value("temperature", "16 C")
        )
    if name == "posted":
        ids = [r.identity for r in args["order"].rows]
        assert set(ids) == inputs.keys()
        return Value(
            key="net",
            coverage=Evidence(source=version("ledger"), kind="all", location="export"),
            rows=tuple(
                Row(identity=k, cells=value("net", s - r).rows[0].cells)
                for k, (s, r) in inputs.items()
            ),
        )
    if name == "sum":
        rows = {r.identity: r.cells[0].value for r in args["net"].rows}
        assert rows == {k: s - r for k, (s, r) in inputs.items()}
        return value("total", sum(s - r for s, r in inputs.values()))
    ref = next(k for k in inputs if f"[{k}]" in inv.path)
    signed, returned = inputs[ref]
    if name == "subtract":
        assert args == {
            "signed": value("signed", signed),
            "returned": value("returned", returned),
        }
        return value("net", signed - returned)
    assert args == {"order": value("order", ref)}
    assert name in ("delivery", "returns")
    return (
        value("signed", signed) if name == "delivery" else value("returned", returned)
    )


def exercise(
    d: Definition,
    identity: str,
    mode: str,
    entries: dict[str, tuple[int, int]],
    expected: int,
) -> None:
    e, j, a = start(d, identity)
    if entries:
        j = supply(
            e,
            j,
            a,
            Value(
                key="order",
                coverage=Evidence(
                    kind="all", source=version("manifest"), location="orders"
                ),
                rows=tuple(
                    Row(identity=k, cells=value("order", k).rows[0].cells)
                    for k in entries
                ),
            ),
        )
        waiting = e.inspect(j, a, 1)
        assert not waiting.ready and not waiting.decisions
        j = supply(e, j, a, value("mode", mode))
    else:
        j = supply(e, j, a, value("site", "station"))
    initial = e.inspect(j, a, 1)
    assert initial.ready
    if mode == "audit":
        assert len(initial.approval) == len(initial.ready) == len(entries)
    halted = False
    for _ in range(100):
        frontier = e.inspect(j, a, 1)
        if frontier.complete:
            break
        if frontier.ready:
            key, inv = next(iter(frontier.ready.items()))
            j, dispatch = e.dispatch(j, key, a, 1, expected=j.revision)
            assert dispatch
            j = e.restore(
                j.model_dump_json().encode(),
                expected_digest=j.fingerprint(),
                commission=j.commission,
            )
            current = e.inspect(j, a, 1)
            assert key in current.outstanding and key not in current.ready
            assert e.dispatch(j, key, a, 1, expected=j.revision) == (j, None)
            if not halted:
                j = e.control(
                    j, Control(action="pause", receipt="brake"), expected=j.revision
                )
                assert not e.inspect(j, a, 1).ready
                halted = True
            receipt = success(inv, charge=1)
            if inv.method.method == "posted":
                coverage = Evidence(
                    source=version("ledger"), kind="all", location="export"
                )
                receipt = receipt.model_copy(
                    update={
                        "inventory": (
                            Citation(key="net", evidence=coverage, coverage=True),
                        )
                    }
                )
            j = e.record(j, receipt, expected=j.revision)
            if not j.active:
                j = e.control(
                    j, Control(action="resume", receipt="on"), expected=j.revision
                )
            j = candidate(e, j, receipt, answer(inv, entries))
            assert e.inspect(j, a, 1).checks
        elif frontier.checks:
            key = next(iter(frontier.checks))
            j = verify(e, j, a, key)
        elif frontier.approval:
            key, inv = next(iter(frontier.approval.items()))
            j = e.approve(
                j,
                Approval(
                    receipt=key,
                    action=key,
                    rule="owner",
                    authorization=a.authorization,
                    expires=10,
                ),
                a,
                1,
                expected=j.revision,
            )
            denied = a.model_copy(update={"denied_paths": (inv.path,)})
            assert key not in e.inspect(j, denied, 1).ready
            try:
                e.dispatch(j, key, denied, 1, expected=j.revision)
            except Refused:
                pass
            else:
                raise AssertionError("revoked path dispatched")
        else:
            raise AssertionError(frontier.waiting)
    assert frontier.complete and not frontier.signed
    product = next(iter(frontier.deliverable.values()))
    if entries:
        assert product.examination.value == value("total", expected)
        assert len(j.dispatches) == (3 * len(entries) + 1 if mode == "audit" else 2)
    else:
        cells = product.examination.value.rows[0].cells
        assert {c.column: c.value for c in cells} == {
            "wind": "NW",
            "temperature": "16 C",
        }
    assert frontier.paid == len(j.dispatches) and not frontier.reserved
    j = e.sign(
        j,
        Signoff(target=Delivery.of(product), receipt="signed"),
        a,
        1,
        expected=j.revision,
    )
    assert e.inspect(j, a, 1).signed
    # A withdrawn item must invalidate dependent parent deliveries too.
    changed = a.model_copy(update={"revoked_products": (j.products[0].fingerprint(),)})
    assert not e.inspect(j, changed, 1).deliverable
    print(
        identity,
        mode,
        "dispatches",
        len(j.dispatches),
        "accepted",
        len(j.products),
        "PASS",
    )


def consume() -> None:
    assert not any(
        "planning" in k or "formal_method_compiler" in k for k in sys.modules
    )
    data = sys.stdin.buffer.read().splitlines()
    assert len(data) == 3
    for line in data:
        pin, raw = line.split(b" ", 1)
        definition = decode(Definition, raw)
        assert pin.decode() == definition.fingerprint()
        assert b"unused" not in raw and b'"trace"' not in raw
        if definition.root.method == "three_year_profit":
            from annual_delivery import check_annual

            check_annual(definition)
        elif definition.root.method == "orders":
            exercise(definition, "one", "audit", {"west": (8, 1), "east": (4, 2)}, 9)
            exercise(definition, "two", "posted", {"north": (11, 3)}, 8)
            exercise(
                definition,
                "three",
                "audit",
                {"east": (5, 5), "north": (7, 2), "south": (1, 1)},
                5,
            )
        else:
            assert definition.root.method == "observatory"
            exercise(definition, "four", "records", {}, 0)
