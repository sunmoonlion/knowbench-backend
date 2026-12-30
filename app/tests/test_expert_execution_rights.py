"""The application grants each use. These samples contain no real market operation."""

import pytest
from commission_batches import fleet, roster
from commission_example import start, success, supply, uses

from app.domain.execution.engine import Refused
from app.domain.execution.rights import Entitlement, MethodUse


def commercial():
    e, j, a = start(fleet())
    terms = Entitlement(
        kind="per_use",
        reference="order.17",
        registration="registry.1",
        agreement="contract.4",
    )
    c = j.commission.model_copy(
        update={"beneficiary": "organization", "entitlement": terms}
    )
    a = a.model_copy(
        update={"methods": uses(e, c, collection="holding", reservation="occupied")}
    )
    j = supply(e, e.start(c), a, roster("a", "b"))
    return e, j, a


def test_paid_collection_and_occupancy_are_different_from_owner_and_registration():
    e, j, a = commercial()
    c = j.commission
    for info, reason in [
        ({}, "collection_pending"),
        ({"collection": "holding"}, "reservation_pending"),
    ]:
        pending = a.model_copy(update={"methods": uses(e, c, **info)})
        v = e.inspect(j, pending, 1)
        assert not v.ready and v.waiting["root"] == reason
    root, child = a.methods
    for change in (
        {"beneficiary": a.owner},
        {"commission": "e" * 64},
        {
            "entitlement": root.use.entitlement.model_copy(
                update={"reference": "another-order"}
            )
        },
        {
            "entitlement": root.use.entitlement.model_copy(
                update={"registration": "another-version"}
            )
        },
    ):
        switched = root.model_copy(update={"use": root.use.model_copy(update=change)})
        invalid = a.model_copy(update={"methods": (switched, child)})
        assert e.inspect(j, invalid, 1).waiting["root"] == "method_access"
    assert len(e.inspect(j, a, 1).ready) == 2


def test_resuming_from_another_client_cannot_consume_another_reservation():
    e, j, a = commercial()
    ((key, first), *_) = e.inspect(j, a, 1).ready.items()
    j, dispatch = e.dispatch(j, key, a, 1, expected=j.revision)
    assert dispatch
    root, inside = dispatch.methods
    assert root.use.reservation == "occupied" and root.use.collection == "holding"
    assert inside.use.entitlement.kind == "included"
    assert inside.use.reservation is inside.use.collection is None
    j = e.restore(
        j.model_dump_json().encode(),
        expected_digest=j.fingerprint(),
        commission=j.commission,
    )
    replacement = a.model_copy(
        update={
            "methods": uses(
                e, j.commission, collection="holding", reservation="different"
            )
        }
    )
    v = e.inspect(j, replacement, 2)
    assert (
        not v.ready and v.outstanding == (key,) and v.waiting["root"] == "use_changed"
    )
    lost = a.model_copy(update={"methods": ()})
    j = e.record(j, success(first), expected=j.revision)
    v = e.inspect(j, lost, 2)
    assert not v.requests and not v.ready and v.paid == 3
    (second,) = e.inspect(j, a, 2).ready
    j, next_dispatch = e.dispatch(j, second, a, 2, expected=j.revision)
    assert next_dispatch and next_dispatch.methods[0].use == root.use
    assert len(j.dispatches) == 2 and len(e.inspect(j, a, 2).outstanding) == 1


def test_included_use_cannot_be_lifted_or_issued_at_a_different_site_or_object():
    e, j, a = commercial()
    root, inner = a.methods
    with pytest.raises(Refused, match="commission_mismatch"):
        e.start(j.commission.model_copy(update={"entitlement": inner.use.entitlement}))
    with pytest.raises(ValueError, match="exact parent"):
        MethodUse.model_validate({**inner.use.model_dump(), "site": ()})
    for change in (
        {"site": ("other",)},
        {"parent": "a" * 64},
        {"method": e.root.version},
    ):
        moved = inner.model_copy(update={"use": inner.use.model_copy(update=change)})
        switched = a.model_copy(update={"methods": (root, moved)})
        assert not e.inspect(j, switched, 1).ready
    narrowed = inner.model_copy(update={"paths": ("root/read[b]",), "expires": 3})
    restricted = a.model_copy(update={"methods": (root, narrowed)})
    v = e.inspect(j, restricted, 2)
    assert v.waiting["root/read[a]"] == "method_access"
    ((key, inv),) = v.ready.items()
    assert inv.path == "root/read[b]"
    with pytest.raises(Refused, match="not_ready"):
        e.dispatch(j, key, restricted, 3, expected=j.revision)
    assert not j.dispatches
