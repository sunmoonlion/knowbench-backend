"""A single object, an entire list and a joint deliverable have different evidence."""

import pytest
from commission_batches import approved, begin, send
from commission_example import (
    admitted,
    candidate,
    start,
    success,
    supply,
    value,
    verify,
)

from app.domain.execution.engine import Refused
from app.domain.execution.records import Delivery, Signoff


def test_each_level_reviews_the_object_before_it_is_signable():
    e, j, a = begin("a", "b", nested=True)
    j = send(e, j, a, "a")
    for path, identity in (
        ("root/read/read[a]", None),
        ("root/read", "a"),
        ("root", "a"),
    ):
        v = e.inspect(j, a, 1)
        assert not v.members and not v.deliverable
        ((key, check),) = v.checks.items()
        assert (check.path, check.object_id) == (path, identity)
        j = verify(e, j, a, key)
    v = e.inspect(j, a, 1)
    assert not v.complete and not v.deliverable
    item = ("count", "a")
    sign = Signoff(receipt="first", target=Delivery.of(v.members[item]))
    for edit in ({"object_id": "b"}, {"commission": "9" * 64}, {"object_id": None}):
        with pytest.raises(Refused, match="not_deliverable"):
            e.sign(
                j,
                sign.model_copy(update={"target": sign.target.model_copy(update=edit)}),
                a,
                1,
                expected=j.revision,
            )
    j = e.sign(j, sign, a, 1, expected=j.revision)
    j = e.restore(
        j.model_dump_json().encode(),
        expected_digest=j.fingerprint(),
        commission=j.commission,
    )
    assert (
        e.sign(
            j, sign.model_copy(update={"receipt": "second"}), a, 1, expected=j.revision
        )
        == j
    )
    assert e.inspect(j, a, 1).signed_members == {item}
    deny = a.model_copy(update={"withheld_items": (item,)})
    assert not e.inspect(j, deny, 1).members
    with pytest.raises(Refused):
        e.sign(j, sign, deny, 1, expected=j.revision)
    j, v = approved(e, send(e, j, a, "b"), a)
    assert v.complete and not v.signed and len(v.members) == 2
    assert v.signed_members == {item}
    assert not e.inspect(j, deny, 1).deliverable
    total = Signoff(receipt="total", target=Delivery.of(v.deliverable["count"]))
    j = e.sign(j, total, a, 1, expected=j.revision)
    assert e.inspect(j, a, 1).signed


def test_partial_acceptance_requires_terminal_receipts_and_sufficient_objects():
    e, j, a = begin("a", "b", "c", minimum=2, early=False)
    j = send(e, j, a, "a", "failed")
    j, v = approved(e, send(e, j, a, "b"), a)
    assert not v.members and not v.deliverable
    j, v = approved(e, send(e, j, a, "c"), a)
    assert v.complete and v.paid == 7
    assert v.exclusions["root/read[a]"].receipt == j.receipts[0].fingerprint()
    assert [r.identity for r in v.deliverable["count"].examination.value.rows] == [
        "b",
        "c",
    ]


def test_unknown_is_never_an_exclusion_or_an_invitation_to_resend():
    e, j, a = begin("a", "b", minimum=1)
    j = send(e, j, a, "a", "unknown")
    j, v = approved(e, send(e, j, a, "b"), a)
    assert not v.complete and not v.deliverable and not v.exclusions
    assert v.outstanding == (j.receipts[0].action,) and not v.ready
    assert set(v.members) == {("count", "b")}


@pytest.mark.parametrize(
    ("early", "required", "minimum", "live"),
    [
        (False, (), None, False),
        (False, (), 2, False),
        (False, ("a",), 1, False),
        (True, (), None, True),
        (True, ("a",), 1, True),
    ],
)
def test_failure_cancels_only_actions_with_no_remaining_use(
    early, required, minimum, live
):
    e, j, a = begin("a", "b", early=early, required=required, minimum=minimum)
    j = send(e, j, a, "a", "failed")
    v = e.inspect(j, a, 1)
    assert bool(v.ready) == live
    if live:
        j, v = approved(e, send(e, j, a, "b"), a)
        assert not v.complete and not v.deliverable
        assert set(v.members) == {("count", "b")}


def test_tightened_batch_limit_does_not_silently_crop_the_roster():
    e, j, a = begin("a", "b")
    a = a.model_copy(
        update={"capacity": a.capacity.model_copy(update={"max_batch": 1})}
    )
    assert not e.inspect(j, a, 1).ready


def test_member_returns_cannot_stand_in_for_an_intermediate_collection_verdict():
    e, j, a = begin("a", nested=True)
    j = send(e, j, a, "a")
    for path in ("root/read/read[a]", "root/read", "root"):
        v = e.inspect(j, a, 1)
        key = next(k for k, check in v.checks.items() if check.path == path)
        j = verify(e, j, a, key)
    v = e.inspect(j, a, 1)
    assert v.members and not v.deliverable
    ((key, pending),) = v.checks.items()
    assert pending.path == "root/read" and pending.object_id is None
    j = verify(e, j, a, key)
    ((_, total),) = e.inspect(j, a, 1).checks.items()
    assert total.path == "root" and total.object_id is None
    assert j.products[-1].fingerprint() in total.origins


def test_joint_criterion_stays_in_the_signed_proof_even_for_an_independent_output():
    d = admitted(multiple=True)
    m = d.methods[0]
    first, second = m.checks
    checks = (first.model_copy(update={"requires": ("balance",)}), second)
    d = d.model_copy(
        update={"methods": (m.model_copy(update={"checks": checks, "approvals": ()}),)}
    )
    e, j, a = start(d)
    j = supply(e, j, a, value("order", 1))
    ((action, inv),) = e.inspect(j, a, 1).ready.items()
    j, _ = e.dispatch(j, action, a, 1, expected=j.revision)
    r = success(inv)
    j = e.record(j, r, expected=j.revision)
    j = candidate(e, j, r, value("balance", 1), value("count", 1))
    v = e.inspect(j, a, 1)
    assert v.waiting["root:count"] == "joint_acceptance"
    ((key, other),) = v.checks.items()
    assert other.value.key == "balance"
    j = verify(e, j, a, key)
    j, v = approved(e, j, a)
    proof = j.products[0].fingerprint()
    assert proof in v.deliverable["count"].examination.origins
    assert not e.inspect(
        j, a.model_copy(update={"revoked_products": (proof,)}), 1
    ).deliverable
