import json

import pytest
from commission_example import value
from instant_example import adopted, comparison, leaf, role, sample
from test_instant_execution import complete, edit

from app.domain.execution.admission import Refused
from app.domain.instant.handoff import Consent, DeliveryEvidence, confirm, preview
from app.domain.instant.strategy import plan
from app.domain.planning.catalog import Boundary
from app.domain.planning.search import Budget
from app.domain.planning.seed import receive


def blocked():
    original, ready, absent = map(role, ("measurement", "coverage", "formula"))
    run, cat = sample(
        (leaf("sensitive", ready, original),),
        (original,),
        (ready, absent),
        known=(value(original.key, 73156),),
    )
    return run, cat, frozenset(cat.vocabulary.terms)


def test_missing_outputs_keep_only_term_references_and_proven_relations():
    run, cat, allowed = blocked()
    result = plan(run, cat)
    assert result.state == "no_route"
    view = preview(run, result, allowed)
    assert view.content.basis == "uncovered" and len(view.content.hints) == 1
    assert view.content.hints[0].produces[0].term_id == "coverage"
    assert view.content.unresolved[0][0].term_id == "formula"
    consent = Consent(
        actor=run.order.owner, seen=view.fingerprint(), receipt="approval"
    )
    wire = confirm(run, result, allowed, consent)
    assert receive(wire, allowed) == view.content
    assert confirm(run, result, allowed, edit(consent, receipt="new")) == wire
    assert all(
        s not in wire.decode()
        for s in [
            "operator",
            "customer",
            "73156",
            "受限原话",
            "sensitive",
            "approval",
            view.source,
            "local-0",
            "CNY",
        ]
    )
    for wrong in (edit(consent, actor="other"), edit(consent, seen=view.source)):
        with pytest.raises(Refused):
            confirm(run, result, allowed, wrong)
    with pytest.raises(ValueError, match="unavailable_seed_terms"):
        confirm(
            run, result, allowed - frozenset(view.content.hints[0].needs[0]), consent
        )
    with pytest.raises(ValueError):
        receive(json.dumps({**json.loads(wire), "execution": "bad"}).encode(), allowed)
    with pytest.raises(Refused):
        confirm(edit(run, operation="new"), result, allowed, consent)


@pytest.mark.parametrize(
    "problem", ["restricted", "unavailable", "incomplete", "limit"]
)
def test_do_not_export_pending_or_exhausted_as_missing_capability(problem):
    run, cat, allowed = blocked()
    if problem == "limit":
        run = edit(run, budget=Budget(goals=1))
    else:
        cat = edit(
            cat,
            findings=(
                Boundary(
                    requirement=run.order.request.outputs[1],
                    reason=problem,
                    evidence="ticket",
                ),
            ),
        )
    choice = plan(run, cat)
    assert choice.state == ("recover" if problem == "unavailable" else problem)
    with pytest.raises(Refused):
        preview(run, choice, allowed)


def test_only_currently_accessible_signed_delivery_can_seed_a_new_method():
    run, cat = comparison()
    choice = plan(run, cat)
    allowed = frozenset(cat.vocabulary.terms)
    p = adopted(run, cat)
    e, j, a = complete()
    delivered = DeliveryEvidence(p, e, j, a, 11)
    view = preview(run, choice, allowed, delivered)
    assert view.content.basis == "delivered" and len(view.content.hints) == 3
    approved = Consent(actor=p.owner, seen=view.fingerprint(), receipt="permission")
    data = confirm(run, choice, allowed, approved, delivered)
    assert b"73156" not in data and b"purchase" not in data and b"confirm" not in data
    for invalid in (
        None,
        DeliveryEvidence(p, e, edit(j, signoffs=()), a, 11),
        DeliveryEvidence(p, e, j, edit(a, methods=()), 11),
        DeliveryEvidence(p, e, j, a, 1000),
    ):
        with pytest.raises(Refused):
            confirm(run, choice, allowed, approved, invalid)
