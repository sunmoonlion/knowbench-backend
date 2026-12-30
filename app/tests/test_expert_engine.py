import hashlib
import json
from pathlib import Path

import pytest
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

from app.domain.execution.admission import Registered
from app.domain.execution.engine import Engine, Refused
from app.domain.execution.records import (
    Access,
    Approval,
    Control,
    Delivery,
    Invocation,
    Journal,
    Receipt,
    Retry,
    Signoff,
    Verdict,
)
from app.domain.method_contract import model


def ready() -> tuple[Engine, Journal, Access, Invocation]:
    e, j, a = start(admitted())
    assert not e.inspect(j, a, 1).approval
    j = supply(e, j, a, value("order", 34))
    inv = next(iter(e.inspect(j, a, 1).approval.values()))
    key = inv.fingerprint()
    with pytest.raises(Refused):
        e.dispatch(j, key, a, 1, expected=j.revision)
    consent = Approval(
        receipt="owner",
        action=key,
        authorization=a.authorization,
        rule="owner",
        expires=8,
    )
    j = e.approve(j, consent, a, 1, expected=j.revision)
    return e, j, a, inv


def sent() -> tuple[Engine, Journal, Access, Invocation]:
    e, j, a, inv = ready()
    j, intent = e.dispatch(j, inv.fingerprint(), a, 2, expected=j.revision)
    assert intent and intent.invocation == inv
    return e, j, a, inv


def test_lock_and_registration():
    root = Path(model.__file__).resolve().parents[3]
    lock = json.loads((root / "contracts/expert-definition.lock.json").read_text())
    planner = (root / "app/domain/planning").glob("*.py")
    assert lock["planning"]["version"] == "sunmoon.planning.1"
    assert {
        f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in planner
    } == lock["planning"]["files"]
    files = Path(model.__file__).parent.glob("*.py")
    assert {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in files} == lock[
        "files"
    ]
    assert (
        lock["schema"]
        == hashlib.sha256(
            json.dumps(model.Definition.model_json_schema(), sort_keys=True).encode()
        ).hexdigest()
    )
    d = admitted()
    with pytest.raises(Refused):
        Engine(d.model_dump_json().encode(), authority=Registered(digest="a" * 64))
    with pytest.raises(ValueError):
        Engine(
            d.model_dump_json().replace('"methods":', '"plan":[], "methods":').encode(),
            authority=Registered(digest=d.fingerprint()),
        )


def test_recheck_before_claiming_and_no_cross_account_or_input_edits():
    e, j, a, i = ready()
    key = i.fingerprint()
    assert key in e.inspect(j, a, 7).ready
    assert not e.inspect(j, a, 8).ready
    for change in (
        {"rights": ()},
        {"methods": ()},
        {"allowed_inputs": ()},
        {"authorization": "another"},
        {"denied_paths": ("root",)},
        {"commission": "other"},
        {"owner": "other"},
        {"expires": 2},
    ):
        with pytest.raises(Refused):
            e.dispatch(j, key, a.model_copy(update=change), 2, expected=j.revision)
    with pytest.raises(Refused):
        supply(e, j, a, value("order", 35))
    with pytest.raises(Refused, match="stale_revision"):
        e.dispatch(j, key, a, 1, expected=j.revision - 1)
    _, short, a = start(admitted(), limit=9)
    short = supply(e, short, a, value("order", 34))
    assert e.inspect(short, a, 1).waiting["root"] == "budget"


def test_unknown_result_does_not_reissue_even_after_restore_or_stop():
    e, j, a, i = sent()
    k = i.fingerprint()
    actual = success(i)
    unknown = Receipt(
        currency="CNY",
        receipt="timeout",
        action=k,
        path=i.path,
        attempt=i.attempt,
        implementation=i.implementation,
        outcome="unknown",
    )
    j = e.record(j, unknown, expected=j.revision)
    j = e.restore(
        j.model_dump_json().encode(),
        expected_digest=j.fingerprint(),
        commission=j.commission,
    )
    v = e.inspect(j, a, 4)
    assert v.outstanding == (k,) and not v.ready and v.reserved == 10
    assert e.dispatch(j, k, a, 4, expected=j.revision) == (j, None)
    with pytest.raises(Refused):
        e.retry(j, Retry(action=k, receipt="retry"), expected=j.revision)
    with pytest.raises(Refused, match="foreign"):
        e.record(j, actual.model_copy(update={"path": "wrong"}), expected=j.revision)
    with pytest.raises(Refused, match="conflicting"):
        e.record(j, unknown.model_copy(update={"attempt": 2}), expected=j.revision)
    j = e.control(j, Control(receipt="stop", action="stop"), expected=j.revision)
    assert not e.inspect(j, a, 1).ready
    j = e.record(j, actual, expected=j.revision)
    assert e.record(j, actual, expected=j.revision) == j
    assert j.charges() == (3, 0)
    with pytest.raises(Refused):
        e.control(j, Control(receipt="reopen", action="resume"), expected=j.revision)
    with pytest.raises(Refused):
        candidate(e, j, actual, value("count", 3))


def test_retry_only_after_explicit_no_effect_and_fresh_approval():
    e, j, a, i = sent()
    k = i.fingerprint()
    negative = Receipt(
        currency="CNY",
        receipt="negative",
        action=k,
        path=i.path,
        attempt=1,
        charge=0,
        implementation=i.implementation,
        outcome="no_effect",
    )
    j = e.record(j, negative, expected=j.revision)
    assert not e.inspect(j, a, 3).ready
    j = e.retry(j, Retry(receipt="confirmed", action=k), expected=j.revision)
    second = next(iter(e.inspect(j, a, 3).approval.values()))
    assert second.attempt == 2 and second.fingerprint() != k
    with pytest.raises(Refused, match="conflicting_effect"):
        e.record(j, success(i), expected=j.revision)


@pytest.mark.parametrize(
    "payload",
    [
        b'{"values":[],"approved":true}',
        b'{"values":[]} text',
        b'{"values":[],"values":[]}',
        b'{"missing":[]}',
        b'{"values":',
        b'{"values":[{"key":"count","rows":[{"cells":[{"value":true}]}]}]}',
        b'{"values":[{"key":"count","rows":[{"cells":[{"value":1}]}]}],'
        b'"missing":[{"key":"count","reason":"conflict"}]}',
    ],
)
def test_bad_final_never_unlocks_a_downstream_value(payload: bytes):
    e, j, a, i = sent()
    r = success(i)
    j = e.record(j, r, expected=j.revision)
    with pytest.raises(ValueError):
        e.submit(j, r.action, "extract", "c" * 64, payload, expected=j.revision)
    assert not e.inspect(j, a, 1).checks and not e.inspect(j, a, 1).deliverable


def test_no_acceptance_without_matching_verdict_and_current_use():
    e, j, a, i = sent()
    r = success(i, charge=None)
    j = e.record(j, r, expected=j.revision)
    j = candidate(e, j, r, value("count", 0))
    pending = e.inspect(j, a, 3)
    assert not pending.deliverable and pending.unsettled
    k = next(iter(pending.checks))
    with pytest.raises(Refused):
        e.assess(
            j,
            Verdict(
                receipt="wrong",
                examination=k,
                rule=version("other"),
                evidence="d" * 64,
                permitted=("deliver",),
                expires=10,
            ),
            a,
            1,
            expected=j.revision,
        )
    j = verify(e, j, a, k)
    assert not e.inspect(j, a, 2).complete
    j = e.record(
        j, r.model_copy(update={"charge": 2, "receipt": "late"}), expected=j.revision
    )
    v = e.inspect(j, a, 2)
    assert v.complete and not v.signed and v.paid == 2
    proof = v.deliverable["count"].fingerprint()
    assert v.deliverable["count"].examination.value == value("count", 0)
    assert not e.inspect(j, a, 100).deliverable
    for delta in (
        {"revoked_products": (proof,)},
        {"allowed_outputs": ()},
        {"rights": ()},
    ):
        changed = a.model_copy(update=delta)
        assert not e.inspect(j, changed, 2).deliverable
    j = e.sign(
        j,
        Signoff(target=Delivery.of(v.deliverable["count"]), receipt="accept"),
        a,
        2,
        expected=j.revision,
    )
    assert e.inspect(j, a, 2).signed


def test_proof_cannot_cross_commissions_and_unverified_fields_stay_missing():
    e, j, a = start(admitted(multiple=True))
    j = supply(e, j, a, value("order", 45))
    action = next(iter(e.inspect(j, a, 1).approval))
    j = e.approve(
        j,
        Approval(
            receipt="a", action=action, rule="owner", authorization="epoch", expires=20
        ),
        a,
        1,
        expected=j.revision,
    )
    j, dispatch = e.dispatch(j, action, a, 1, expected=j.revision)
    assert dispatch
    r = success(dispatch.invocation)
    j = e.record(j, r, expected=j.revision)
    raw = (
        b'{"values":[{"key":"count","rows":[{"cells":[{"value":0}]}]}],'
        b'"missing":[{"key":"balance","reason":"incomplete"}]}'
    )
    j = e.submit(j, action, "extract", "c" * 64, raw, expected=j.revision)
    j = verify(e, j, a, next(iter(e.inspect(j, a, 2).checks)))
    result = e.inspect(j, a, 3)
    assert set(result.deliverable) == {"count"} and not result.complete
    other = start(admitted(multiple=True), "second")[1]
    with pytest.raises(Refused):
        e.restore(
            j.model_dump_json().encode(),
            expected_digest=j.fingerprint(),
            commission=other.commission,
        )
    with pytest.raises(Refused):
        e.record(other, r, expected=other.revision)


def test_correct_value_and_real_reference_from_another_item_stay_blocked():
    from app.domain.execution.records import Citation
    from app.domain.method_contract.values import Evidence

    e, j, a, i = sent()
    ref = Evidence(kind="line", source=version("original"), location="row3")
    receipt = success(i).model_copy(
        update={"inventory": (Citation(key="other_output", evidence=ref),)}
    )
    j = e.record(j, receipt, expected=j.revision)
    v = value("count", 2)
    cited = v.model_copy(
        update={"rows": (v.rows[0].model_copy(update={"evidence": (ref,)}),)}
    )
    with pytest.raises(Refused, match="unverified_row"):
        candidate(e, j, receipt, cited)
    assert not e.inspect(j, a, 1).checks
    cited_inventory = receipt.model_copy(
        update={
            "receipt": "forged",
            "inventory": (Citation(key="count", evidence=ref),),
        }
    )
    with pytest.raises(Refused, match="conflicting_effect"):
        e.record(j, cited_inventory, expected=j.revision)


def test_rejected_semantic_judgment_is_not_available_even_with_a_valid_citation():
    from app.domain.execution.records import Citation
    from app.domain.method_contract.values import Evidence

    e, j, a, i = sent()
    ref = Evidence(kind="line", source=version("original"), location="row3")
    r = success(i).model_copy(
        update={"inventory": (Citation(key="count", evidence=ref),)}
    )
    j = e.record(j, r, expected=j.revision)
    withdrawn = a.model_copy(update={"denied_sources": (ref.source,)})
    assert not e.inspect(j, withdrawn, 1).requests
    v = value("count", 2)
    j = candidate(
        e,
        j,
        r,
        v.model_copy(
            update={"rows": (v.rows[0].model_copy(update={"evidence": (ref,)}),)}
        ),
    )
    assert not e.inspect(
        j, a.model_copy(update={"denied_sources": (ref.source,)}), 1
    ).checks
    k, request = next(iter(e.inspect(j, a, 1).checks.items()))
    invalid = Verdict(
        receipt="foreign_order",
        examination=k,
        rule=request.rule,
        evidence="a" * 64,
        permitted=(),
        expires=10,
    )
    j = e.assess(j, invalid, a, 1, expected=j.revision)
    v2 = e.inspect(j, a, 1)
    assert not v2.complete and not v2.deliverable and not v2.ready
    assert "unusable_verdict" in v2.waiting.values()


def test_fee_and_attempt_are_not_reusable_on_a_different_order():
    e, j, a, i = sent()
    negative = Receipt(
        currency="CNY",
        receipt="charged",
        action=i.fingerprint(),
        path=i.path,
        attempt=1,
        implementation=i.implementation,
        outcome="no_effect",
        charge=1,
    )
    j = e.record(j, negative, expected=j.revision)
    with pytest.raises(Refused, match="retry_forbidden"):
        e.retry(
            j, Retry(action=i.fingerprint(), receipt="new_bill"), expected=j.revision
        )
    assert j.charges() == (1, 0)
    other = start(admitted(), "next")[1]
    with pytest.raises(Refused):
        e.approve(other, j.approvals[0], a, 2, expected=0)


def test_one_scoped_correction_changes_the_proof_not_the_action():
    from app.domain.execution.records import Candidate, Correction

    e, j, a, i = sent()
    r = success(i)
    j = e.record(j, r, expected=j.revision)
    j = candidate(e, j, r, value("count", 32))
    original = j.submissions[0]
    k, q = next(iter(e.inspect(j, a, 1).checks.items()))
    j = e.assess(
        j,
        Verdict(
            receipt="reject",
            examination=k,
            rule=q.rule,
            evidence="a" * 64,
            permitted=(),
            expires=10,
        ),
        a,
        1,
        expected=j.revision,
    )
    corrected = Candidate(values=(value("count", 23),)).model_dump_json().encode()
    decision = Correction(
        receipt="edit", authorization=a.authorization, previous=original.fingerprint()
    )
    with pytest.raises(Refused, match="correction_forbidden"):
        e.submit(j, r.action, "v2", "c" * 64, corrected, expected=j.revision)
    j = e.submit(
        j,
        r.action,
        "v2",
        "c" * 64,
        corrected,
        expected=j.revision,
        correction=decision,
        access=a,
        now=1,
    )
    pending = e.inspect(j, a, 1)
    assert k not in pending.checks and not pending.deliverable
    assert len(j.dispatches) == len(j.receipts) == 1 and j.charges() == (3, 0)
    assert original == j.submissions[0] and len(j.submissions) == 2
    with pytest.raises(Refused, match="correction_forbidden"):
        e.submit(
            j,
            r.action,
            "v3",
            "c" * 64,
            corrected,
            expected=j.revision,
            correction=decision,
            access=a,
            now=1,
        )
    j = verify(e, j, a, next(iter(pending.checks)))
    assert e.inspect(j, a, 1).deliverable["count"].examination.value == value(
        "count", 23
    )


def test_oversized_settlement_is_retained_but_cannot_unlock_delivery():
    e, j, a, i = sent()
    late = success(i, charge=i.reserve + 1)
    j = e.record(j, late, expected=j.revision)
    j = candidate(e, j, late, value("count", 4))
    v = e.inspect(j, a, 7)
    assert v.paid == 11 and v.reserved == 0
    assert not (v.checks or v.deliverable or v.ready or v.complete)
    assert v.waiting[i.path] == "charge_discrepancy"
    assert e.record(j, late, expected=j.revision) is j


@pytest.mark.parametrize(
    ("independent", "requires"), [(True, ()), (False, ()), (True, ("count",))]
)
def test_failed_parallel_path_preserves_only_promised_independent_work(
    independent: bool,
    requires: tuple[str, ...],
):
    d = admitted(multiple=True)
    first, other = d.methods[0].outputs
    left, right = (
        d.methods[0].model_copy(
            update={
                "version": version(p.key),
                "approvals": (),
                "outputs": (p,),
                "checks": (model.Check(output=p.key, rule=version("check")),),
            }
        )
        for p in (first, other)
    )

    def binding(key: str, step: str | None = None) -> model.Binding:
        return model.Binding(
            target=key, routes=(model.Route(source=model.Source(step=step, port=key)),)
        )

    root = model.Method(
        version=version("joint"),
        purpose="audit",
        inputs=left.inputs,
        outputs=(first, other),
        rights=left.rights,
        checks=(
            left.checks[0],
            right.checks[0].model_copy(
                update={"independent": independent, "requires": requires}
            ),
        ),
        limits=model.Limits(currency="CNY", cost=40),
        calls=tuple(
            model.Call(
                key=m.version.method, method=m.version, inputs=(binding("order"),)
            )
            for m in (left, right)
        ),
        exports=(binding(first.key, first.key), binding(other.key, other.key)),
    )
    e, j, a = start(
        d.model_copy(update={"root": root.version, "methods": (root, left, right)})
    )
    j = supply(e, j, a, value("order", 2))
    before = e.inspect(j, a, 1)
    assert len(before.ready) == 2
    (same,) = a.capacity.quotas
    for change, reason in [
        ({"cost": 19}, "budget"),
        ({"attempts": 1}, "attempts_capacity"),
        ({"quotas": (same.model_copy(update={"attempts": 1}),)}, "resource_capacity"),
    ]:
        restricted = a.model_copy(
            update={"capacity": a.capacity.model_copy(update=change)}
        )
        refused_batch = e.inspect(j, restricted, 1)
        assert not refused_batch.ready and not refused_batch.approval
        assert list(refused_batch.waiting.values()).count(reason) == 2
    first_key = next(k for k, m in before.ready.items() if m.method == left.version)
    j, dispatch = e.dispatch(j, first_key, a, 1, expected=j.revision)
    assert dispatch
    refused = Receipt(
        currency="CNY",
        action=first_key,
        path=dispatch.invocation.path,
        implementation=dispatch.invocation.implementation,
        attempt=1,
        receipt="failure",
        outcome="failed",
        charge=1,
    )
    j = e.record(j, refused, expected=j.revision)
    after = e.inspect(j, a, 1)
    assert after.paid == 1 and not after.complete
    assert bool(after.ready) == (independent and not requires)
    assert len(j.dispatches) == 1 and j.receipts == (refused,)


def test_structured_return_request_comes_from_this_step_only():
    from jsonschema import Draft202012Validator

    e, j, a, i = sent()
    key = i.fingerprint()
    assert not e.inspect(j, a, 2).requests
    j = e.record(j, success(i), expected=j.revision)
    request = e.inspect(j, a, 2).requests[key]
    assert request.fields == e.root.outputs and request.artifact == "c" * 64
    schema = request.schema_for_step()
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    assert validator.is_valid({"missing": [{"key": "count", "reason": "conflict"}]})
    assert validator.is_valid({"values": [value("count", 0).model_dump(mode="json")]})
    assert not validator.is_valid({"approved": True})
    for v in (value("order", 0), value("count", True), value("count", -1)):
        assert not validator.is_valid({"values": [v.model_dump(mode="json")]})
    assert not e.inspect(j, a.model_copy(update={"rights": ()}), 2).requests


@pytest.mark.parametrize(
    ("fact", "allowed", "state"),
    [
        (None, True, "pending"),
        ("desk", True, "met"),
        ("field", True, "unmet"),
        (1, True, "invalid"),
        ("desk", False, "invalid"),
    ],
)
def test_instance_guard_keeps_evidence_without_treating_missing_as_false(
    fact, allowed, state
):
    from app.domain.execution.flow import Wait, check_guard
    from app.domain.execution.records import Argument
    from app.domain.method_contract.values import Cell, Row, Value

    guard = model.Guard(fact=model.Source(step="before", port="mode"), equals="desk")
    sources = {}
    if fact is not None:
        sources["before", "mode"] = Argument(
            value=Value(key="mode", rows=(Row(cells=(Cell(value=fact),)),)),
            origins=("a" * 64,),
            uses=("branch",) if allowed else ("bind",),
        )
    result = check_guard(sources, guard)
    assert result.decision.state == state
    assert result.origins == (("a" * 64,) if fact is not None and allowed else ())
    if state in ("pending", "invalid"):
        with pytest.raises(Wait):
            result.selected()
    else:
        assert result.selected() == (state == "met")


def test_environment_revision_is_rechecked_and_currency_never_inferred():
    e, j, a, inv = ready()
    assert e.demand.attempts == 2 and e.demand.size.cost == 20
    for decision, why in [
        ({"currency": "USD"}, "currency"),
        ({"quotas": ()}, "resource_capacity"),
        ({"cost": 9}, "budget"),
        ({"attempts": 0}, "attempts_capacity"),
    ]:
        changed = a.model_copy(
            update={"capacity": a.capacity.model_copy(update=decision)}
        )
        report = e.inspect(j, changed, 2)
        assert report.waiting["root"] == why and not report.ready
        with pytest.raises(Refused, match="not_ready"):
            e.dispatch(j, inv.fingerprint(), changed, 2, expected=j.revision)
    assert j.charges() == (0, 0)
    with pytest.raises(Refused, match="commission_mismatch"):
        e.start(j.commission.model_copy(update={"currency": "USD"}))
    j, intent = e.dispatch(j, inv.fingerprint(), a, 3, expected=j.revision)
    assert intent and intent.capacity_revision == a.capacity.revision
    with pytest.raises(Refused, match="charge_currency"):
        e.record(
            j, success(inv).model_copy(update={"currency": "USD"}), expected=j.revision
        )
    assert j.charges() == (0, 10)
    j = e.record(j, success(inv), expected=j.revision)
    assert j.charges() == (3, 0)


def test_old_expert_protocol_cannot_be_accepted_under_a_new_pin():
    d = admitted()
    old = d.model_copy(update={"schema_version": "sunmoon.expert.1"})
    with pytest.raises(ValueError, match="schema_version"):
        Engine(
            old.model_dump_json().encode(),
            authority=Registered(digest=old.fingerprint()),
        )
