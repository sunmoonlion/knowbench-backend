"""One definition, several commissions and a new disclosure between two reads."""

import pytest
from commission_example import admitted, start, success
from pydantic import ValidationError

from app.domain.execution.editions import (
    CatalogReply,
    Cycle,
    DeliveryFact,
    Edition,
    ReadGrant,
    ReadRequest,
    Unavailable,
    select,
)
from app.domain.execution.engine import Refused
from app.domain.execution.records import Input
from app.domain.method_contract.model import ReadingPolicy, Version
from app.domain.method_contract.values import Cell, Evidence, Row, Value


def defined(*, original=False):
    d = admitted()
    m = d.methods[0]
    p = m.inputs[0]
    policy = ReadingPolicy(
        kind="report",
        formats=("table", "page"),
        source="issuer",
        modes=("latest", "fixed", "as_of", "subscription"),
        initial_only=original,
        max_age_seconds=5,
    )
    source = p.model_copy(
        update={
            "meaning": p.meaning.model_copy(
                update={"evidence": ("report",), "reading": policy}
            )
        }
    )
    return d.model_copy(
        update={
            "methods": (m.model_copy(update={"inputs": (source,), "approvals": ()}),)
        }
    )


def edition(revision):
    return Edition(
        version=Version(method="issuer", revision=revision),
        initial=revision == "one",
        disclosed=10 if revision == "one" else 30,
        discovered=25 if revision == "one" else 31,
        effective=9,
        obtained=32,
        formats=("page", "table"),
        locations=("page12",),
        replaces=None if revision == "one" else "one",
    )


def arrange(mode="latest", at=40, *, identity="first", original=False):
    e, j, a = start(defined(original=original), identity)
    req = ReadRequest(
        commission=j.commission.fingerprint(),
        use=a.methods[0].use.fingerprint(),
        path="root",
        method=e.root.version,
        direction="input",
        port="order",
        period="FY",
        source="issuer",
        scope="a" * 64,
        object_id="company",
        mode=mode,
        at=at,
        timezone="Asia/Shanghai",
        revision="one" if mode == "fixed" else None,
        cycle=Cycle(
            subscription="client", number="cycle1", delivery_revision="published"
        )
        if mode == "subscription"
        else None,
    )
    versions = (edition("one"), edition("two"))
    fact = CatalogReply(
        request=req.fingerprint(),
        checked=40,
        covered_through=40 if mode in ("latest", "as_of") else None,
        complete=True,
        evidence="c" * 64,
        editions=versions,
        delivery=DeliveryFact(
            cycle=req.cycle,
            complete=True,
            member="company",
            version=versions[0].version,
        )
        if req.cycle
        else None,
    )
    grants = tuple(
        ReadGrant(
            receipt="grant" + s.version.revision,
            request=req.fingerprint(),
            beneficiary=a.owner,
            purpose=j.commission.purpose,
            formats=s.formats,
            locations=s.locations,
            version=s.version,
            expires=70,
        )
        for s in versions
    )
    return e, j, a.model_copy(update={"reads": grants}), req, fact


def material(source, location="page12", reading="use"):
    citation = Evidence(
        kind="report", source=source, location=location, reading=reading
    )
    return Input(
        receipt="input",
        value=Value(
            key="order", rows=(Row(cells=(Cell(value=12),), evidence=(citation,)),)
        ),
    )


@pytest.mark.parametrize(
    ("mode", "at", "expected"),
    [
        ("latest", 40, "two"),
        ("as_of", 20, "one"),
        ("as_of", 35, "two"),
        ("fixed", 40, "one"),
        ("subscription", 40, "one"),
    ],
)
def test_selection_handles_late_discovery_and_preserves_the_exact_receipt(
    mode, at, expected
):
    e, j, a, q, facts = arrange(mode, at)
    j = e.pin_reading(j, q, facts, "use", a, 40, expected=j.revision)
    assert j.readings[0].edition.version.revision == expected
    assert j.readings[0].covered_through == facts.covered_through
    assert j.readings[0].request.at == at and j.readings[0].selected_at == 40
    assert e.pin_reading(j, q, facts, "use", a, 42, expected=j.revision) == j
    with pytest.raises(Refused, match="original_selection_pinned"):
        e.pin_reading(j, q, facts, "other", a, 42, expected=j.revision)
    version_used = j.readings[0].edition.version
    j = e.supply(j, material(version_used), a, 41, expected=j.revision)
    j = e.restore(
        j.model_dump_json().encode(),
        expected_digest=j.fingerprint(),
        commission=j.commission,
    )
    ((k, inv),) = e.inspect(j, a, 50).ready.items()
    assert not e.inspect(j, a, 70).ready
    assert not e.inspect(j, a.model_copy(update={"reads": ()}), 50).ready
    j, dispatched = e.dispatch(j, k, a, 50, expected=j.revision)
    assert dispatched and len(dispatched.reads) == 1
    use = dispatched.reads[0]
    assert (use.object_id, use.version, use.location, use.grant) == (
        "company",
        version_used,
        "page12",
        "grant" + expected,
    )
    j = e.record(j, success(inv), expected=j.revision)
    assert not e.inspect(j, a, 71).requests
    assert e.inspect(j, a, 71).paid == 3 and len(j.dispatches) == 1


@pytest.mark.parametrize(
    ("mode", "at", "covered_through", "error"),
    [
        ("latest", 40, None, "freshness_unknown"),
        ("latest", 40, 34, "freshness_unknown"),
        ("as_of", 35, None, "cutoff_not_checked"),
        ("as_of", 35, 34, "cutoff_not_checked"),
        ("latest", 40, 41, "invalid_catalog"),
    ],
)
def test_recent_check_does_not_prove_coverage(mode, at, covered_through, error):
    e, j, a, q, facts = arrange(mode, at)
    reply = facts.model_copy(update={"covered_through": covered_through})
    with pytest.raises(Refused, match=error):
        e.pin_reading(j, q, reply, "use", a, 42, expected=0)
    assert not j.readings


@pytest.mark.parametrize(("mode", "at"), [("latest", 40), ("as_of", 35)])
def test_exact_coverage_boundary_is_pinned_to_the_original_receipt(mode, at):
    e, j, a, q, facts = arrange(mode, at)
    boundary = facts.model_copy(update={"covered_through": 35})
    j = e.pin_reading(j, q, boundary, "use", a, 42, expected=0)
    j = e.restore(
        j.model_dump_json().encode(),
        expected_digest=j.fingerprint(),
        commission=j.commission,
    )
    (reading,) = j.readings
    assert (reading.covered_through, reading.checked, reading.selected_at) == (
        35,
        40,
        42,
    )
    assert e.pin_reading(j, q, boundary, "use", a, 50, expected=j.revision) == j
    with pytest.raises(Refused, match="conflicting_receipt"):
        e.pin_reading(j, q, facts, "use", a, 50, expected=j.revision)


def test_zero_tolerance_requires_coverage_through_the_requested_instant():
    *_, q, facts = arrange()
    policy = ReadingPolicy(
        kind="report", modes=("latest",), formats=("page",), max_age_seconds=0
    )
    with pytest.raises(Unavailable, match="freshness_unknown"):
        select(q, facts.model_copy(update={"covered_through": 39}), policy, 40)
    assert select(q, facts, policy, 40).version.revision == "two"


def test_check_time_alone_is_not_a_catalog_contract():
    *_, facts = arrange()
    with pytest.raises(ValidationError, match="covered_through"):
        CatalogReply.model_validate(facts.model_dump(exclude={"covered_through"}))


def test_first_disclosure_cannot_be_replaced_by_an_amended_edition():
    e, j, a, q, facts = arrange(original=True)
    j = e.pin_reading(j, q, facts, "use", a, 40, expected=j.revision)
    assert j.readings[0].edition.initial
    for bad in [
        material(edition("two").version),
        material(edition("one").version, location="other"),
        material(edition("one").version, reading="wrong"),
    ]:
        with pytest.raises(Refused, match="unavailable_input"):
            e.supply(j, bad, a, 41, expected=j.revision)


def test_catalog_freshness_coverage_and_use_entitlement_do_not_replace_each_other():
    e, j, a, q, facts = arrange()
    revised = edition("two")
    for delta, error in [
        ({"checked": 32, "covered_through": 32}, "freshness_unknown"),
        ({"complete": False}, "coverage_incomplete"),
        ({"request": "1" * 64}, "wrong_selection"),
        (
            {
                "editions": (
                    edition("one"),
                    revised.model_copy(update={"formats": ("page",)}),
                )
            },
            "missing_read_format",
        ),
        (
            {
                "editions": (
                    edition("one"),
                    revised.model_copy(update={"disclosed": None}),
                )
            },
            "disclosure_unknown",
        ),
        (
            {
                "editions": (
                    edition("one"),
                    revised.model_copy(update={"obtained": None}),
                )
            },
            "missing_material",
        ),
        (
            {
                "editions": (
                    edition("one"),
                    revised.model_copy(update={"replaces": None}),
                )
            },
            "ambiguous_or_missing",
        ),
    ]:
        with pytest.raises(Refused, match=error):
            e.pin_reading(
                j, q, facts.model_copy(update=delta), "use", a, 40, expected=0
            )
    for delta in (
        {"beneficiary": "other"},
        {"purpose": "other"},
        {"formats": ("table",)},
        {"expires": 40},
    ):
        other = a.model_copy(
            update={"reads": (a.reads[0], a.reads[1].model_copy(update=delta))}
        )
        with pytest.raises(Refused, match="read_not_granted"):
            e.pin_reading(j, q, facts, "use", other, 40, expected=0)
    _, _, other, _, _ = arrange(identity="other")
    with pytest.raises(Refused, match="wrong_read_request"):
        e.pin_reading(j, q, facts, "use", other, 40, expected=0)


def test_another_cycle_or_an_unfinished_member_is_not_a_result():
    e, j, a, q, facts = arrange("subscription")
    for delta in (
        {"member": "elsewhere"},
        {"complete": False},
        {"cycle": q.cycle.model_copy(update={"number": "adjacent"})},
    ):
        delivered = facts.delivery.model_copy(update=delta)
        with pytest.raises(Refused, match="delivery_not_ready"):
            e.pin_reading(
                j,
                q,
                facts.model_copy(update={"delivery": delivered}),
                "use",
                a,
                40,
                expected=0,
            )
