"""Use the same synthetic request in two isolated paths. No DB, network or LLM."""

import sys

from commission_example import candidate, start, success, supply, value, verify
from instant_example import adopted, advice, enter

from app.domain.execution.engine import Engine
from app.domain.execution.records import Access, Delivery, Journal, Signoff
from app.domain.instant.handoff import Consent, DeliveryEvidence, confirm, preview
from app.domain.instant.intake import Fact, Order, specialize
from app.domain.instant.strategy import Round, plan
from app.domain.method_contract.model import Definition
from app.domain.method_contract.wire import decode
from app.domain.planning.approach import Brief, Outline, propose
from app.domain.planning.catalog import Catalog
from app.domain.planning.draft import Draft
from app.domain.planning.search import Budget


def run_case(e: Engine, j: Journal, a: Access) -> Journal:
    for method, out, answer in (
        ("fetch", "signed", "proof"),
        ("independent", "baseline", "computed"),
        ("evaluate", "assessment", "ok"),
    ):
        view = e.inspect(j, a, 11)
        assert len(view.ready) == 1
        key, inv = next(iter(view.ready.items()))
        assert inv.method.method == method
        if method == "evaluate":
            assert "computed" in [
                arg.value.rows[0].cells[0].value for arg in inv.arguments
            ]
            assert "shortcut" not in [
                arg.value.rows[0].cells[0].value for arg in inv.arguments
            ]
        j, dispatch = e.dispatch(j, key, a, 11, expected=j.revision)
        assert dispatch
        receipt = success(inv, charge=1)
        j = e.record(j, receipt, expected=j.revision)
        j = candidate(e, j, receipt, value(out, answer))
        for _ in range(5):
            choices = e.inspect(j, a, 11).checks
            if not choices:
                break
            j = verify(e, j, a, next(iter(choices)))
    done = e.inspect(j, a, 11)
    assert done.complete and not done.signed
    j = e.sign(
        j,
        Signoff(target=Delivery.of(done.deliverable["assessment"]), receipt="received"),
        a,
        11,
        expected=j.revision,
    )
    assert e.inspect(j, a, 11).signed
    return j


def consume() -> None:
    head, req, catalog, brief, outline = sys.stdin.buffer.read().splitlines()
    pin, wire = head.split(b" ", 1)
    definition = decode(Definition, wire)
    assert definition.fingerprint() == pin.decode()
    assert b"shortcut" not in wire and b"instructions" not in wire
    inputs = (value("reading", "sample-one"), value("baseline", "shortcut"))
    e, j, a = start(definition)
    for given in inputs:
        j = supply(e, j, a, given)
    formal = run_case(e, j, a)
    assert all(g.use.entitlement.kind == "included" for g in a.methods if g.use.site)
    d = decode(Draft, req)
    cat = decode(Catalog, catalog)
    # A direct grant for using an externally supplied baseline cannot erase a mandatory judgement.
    explicit = cat.grants[1].model_copy(update={"use": "direct", "receipt": "direct.0"})
    cat = cat.model_copy(update={"grants": (*cat.grants, explicit)})
    order = Order(
        identity="second",
        owner="agentuser",
        revision="r2",
        request=d,
        facts=tuple(
            Fact(
                commission="second",
                beneficiary=d.author,
                revision="r2",
                receipt="known." + v.key,
                value=v,
                expires=99,
            )
            for v in inputs
        ),
    )
    initial = Round(operation="local", order=order, budget=Budget())
    assert plan(initial, cat).state == "outline"
    simplified = order.model_copy(
        update={"request": d.model_copy(update={"instructions": ()})}
    )
    assert plan(initial.model_copy(update={"order": simplified}), cat).state == "direct"
    narrowed, _ = specialize(order)
    new = decode(Brief, brief).model_copy(
        update={
            "draft": narrowed.fingerprint(),
            "operation": initial.operation,
            "order": order.fingerprint(),
        }
    )
    idea = propose(
        narrowed,
        cat.vocabulary,
        new,
        new.fingerprint(),
        decode(Outline, outline).model_dump_json().encode(),
    )
    run = initial.model_copy(update={"advice": advice(idea)})
    result = plan(run, cat)
    chosen = adopted(run, cat)
    e, j, a = enter(run, cat)
    live = run_case(e, j, a)
    assert all(
        g.use.entitlement.kind == "own" for g in a.methods if len(g.use.site) == 1
    )
    assert [x.invocation.method for x in formal.dispatches] == [
        x.invocation.method for x in live.dispatches
    ]
    assert formal.commission.definition != live.commission.definition
    assert not {x.invocation.fingerprint() for x in formal.dispatches}.intersection(
        x.invocation.fingerprint() for x in live.dispatches
    )
    proof = DeliveryEvidence(chosen, e, live, a, 11)
    terms = frozenset(cat.vocabulary.terms)
    view = preview(run, result, terms, proof)
    wire = confirm(
        run,
        result,
        terms,
        Consent(actor=order.owner, seen=view.fingerprint(), receipt="approved"),
        proof,
    )
    assert not any(
        x in wire
        for x in (
            b"sample-one",
            b"shortcut",
            b"known.",
            b"agentuser",
            b"writer",
            b"right.",
            b"second",
            b"proof",
            b"computed",
        )
    )
    sys.stdout.buffer.write(wire)
