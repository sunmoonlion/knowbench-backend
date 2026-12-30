import pytest
from commission_batches import fleet, roster
from commission_example import candidate, success, value, verify
from instant_example import (
    adopted,
    advice,
    comparison,
    enter,
    leaf,
    preview,
    role,
    sample,
)

from app.domain.execution.admission import Confirmed, Refused, Registered
from app.domain.execution.engine import Engine
from app.domain.execution.records import (
    Approval,
    Control,
    Delivery,
    Input,
    Settlement,
    Signoff,
)
from app.domain.execution.rights import Entitlement, StepTerms
from app.domain.instant.adopt import Adoption, adopt
from app.domain.instant.strategy import plan
from app.domain.method_contract.model import Batch, Scalar
from app.domain.planning.draft import CaseRule


def edit(item, **changes):
    return item.model_copy(update=changes)


def test_adopt_current_seen_graph_only():
    run, cat = comparison()
    decision = plan(run, cat)
    receipt = Adoption(
        owner="operator",
        operation=run.operation,
        seen=decision.fingerprint(),
        receipt="chosen",
    )
    for invalid in (
        edit(receipt, seen="0" * 64),
        edit(receipt, owner="customer"),
        edit(receipt, operation="new"),
    ):
        with pytest.raises(Refused, match="stale_adoption"):
            adopt(run, decision, invalid, cat)
    for changed in (
        edit(cat, checked_at=100),
        edit(cat, grants=cat.grants[1:]),
        edit(
            cat, grants=(edit(cat.grants[0], registration="replaced"), *cat.grants[1:])
        ),
    ):
        with pytest.raises(Refused):
            adopt(run, decision, receipt, changed)
    same = adopt(run, decision, receipt, edit(cat, checked_at=50))
    with pytest.raises(Refused, match="changed_order"):
        preview(edit(run, order=edit(run.order, revision="other")), same)


def test_different_authorities_cannot_substitute_for_one_another():
    run, cat = comparison()
    p = adopted(run, cat)
    prep, _ = preview(run, p)
    wire = p.model_dump_json().encode()
    formal = p.definition.model_dump_json().encode()
    decision = Confirmed(
        preparation=prep, seen=prep.fingerprint(), owner=p.owner, receipt="accepted"
    )
    registration = Registered(digest=p.definition.fingerprint())
    for data, auth in (
        (wire, registration),
        (formal, decision),
        (wire, edit(decision, seen=p.fingerprint())),
        (wire, edit(decision, owner="stranger")),
        (edit(p, commission="another").model_dump_json().encode(), decision),
    ):
        with pytest.raises(ValueError):
            Engine(data, authority=auth)
    e = Engine(wire, authority=decision)
    with pytest.raises(Refused):
        e.start(edit(e.order, identity="other"))
    # Even an independently trusted method cannot consume a plan commission.
    with pytest.raises(Refused):
        Engine(formal, authority=registration).start(
            edit(e.order, definition=registration.digest)
        )


def test_terms_cover_exact_sites_and_reject_package_shortcut():
    run, cat = comparison()
    p = adopted(run, cat)
    prep, _ = preview(run, p)
    t, *others = prep.terms
    fake = Entitlement(
        kind="included", reference="free", registration=t.entitlement.registration
    )
    with pytest.raises(ValueError, match="plan_cannot_bundle"):
        StepTerms(site=t.site, method=t.method, entitlement=fake, fee=0)
    for changed in (
        others,
        [edit(t, method=others[0].method), *others],
        [edit(t, entitlement=edit(t.entitlement, registration="other")), *others],
    ):
        with pytest.raises(Refused, match="changed_step"):
            edit(prep, terms=tuple(changed)).check(p)
    with pytest.raises(Refused, match="changed_prepared"):
        edit(prep, inputs=(("raw", "e" * 64),)).check(p)


def test_confirmation_pins_values_and_their_evidence():
    e, j, a = enter(*comparison(), bind=False)
    assert not e.inspect(j, a, 11).ready
    for changed in (
        Input(receipt="local-0", value=value("raw", 1)),
        Input(receipt="wrong", value=value("raw", 73156)),
    ):
        with pytest.raises(Refused, match="changed_prepared"):
            e.supply(j, changed, a, 11, expected=j.revision)
        with pytest.raises(Refused, match="requires_new_confirmation"):
            e.preview(j, (changed,), a, 11)


def alter(a, method, **updates):
    return edit(
        a,
        methods=tuple(
            edit(g, use=edit(g.use, **updates)) if g.use.method.method == method else g
            for g in a.methods
        ),
    )


def assess_all(e, j, a):
    for _ in range(12):
        checks = e.inspect(j, a, 11).checks
        if not checks:
            return j
        j = verify(e, j, a, next(iter(checks)))
    raise AssertionError("unexpected assessment loop")


def bill(j):
    t = next(t for t in j.commission.terms if t.fee)
    return Settlement(
        receipt="paid",
        site=t.site,
        agreement=t.entitlement.agreement,
        commission=j.commission.fingerprint(),
        reservation="hold." + t.site,
        currency="CNY",
        amount=t.fee,
        outcome="paid",
    )


def complete():
    e, j, a = enter(*comparison(), {"measure": 7}, limit=13)
    assert j.charges() == (0, 0)
    with pytest.raises(Refused):
        e.settle(j, bill(j), expected=j.revision)
    for i, (step, out, n) in enumerate(
        (
            ("measure", "baseline", 73100),
            ("subtract", "delta", 56),
            ("explain", "report", 2),
        )
    ):
        view = e.inspect(j, a, 11)
        if i == 2:
            action = next(iter(view.approval))
            with pytest.raises(Refused):
                e.dispatch(j, action, a, 11, expected=j.revision)
            approval = Approval(
                action=action,
                rule="approve",
                receipt="approved",
                authorization=a.authorization,
                expires=90,
            )
            j = e.approve(j, approval, a, 11, expected=j.revision)
            for stopped in (
                alter(a, step, beneficiary="third"),
                edit(a, authorization="changed"),
            ):
                with pytest.raises(Refused):
                    e.dispatch(j, action, stopped, 11, expected=j.revision)
        action, inv = next(iter(e.inspect(j, a, 11).ready.items()))
        assert inv.method.method == step
        j, sent = e.dispatch(j, action, a, 11, expected=j.revision)
        assert sent
        if i == 0:
            assert j.charges() == (0, 9)
            unknown = edit(
                success(inv),
                receipt="delayed",
                outcome="unknown",
                charge=None,
                artifact=None,
            )
            j = e.record(j, unknown, expected=j.revision)
            j = e.restore(
                j.model_dump_json().encode(),
                expected_digest=j.fingerprint(),
                commission=e.order,
            )
            blocked = e.inspect(j, a, 11)
            assert blocked.outstanding == (action,) and not blocked.ready
            assert e.dispatch(j, action, a, 11, expected=j.revision) == (j, None)
        r = success(inv, charge=1)
        j = e.record(j, r, expected=j.revision)
        assert e.record(j, r, expected=j.revision) is j
        j = candidate(e, j, r, value(out, n))
        j = assess_all(e, j, a)
    before = e.inspect(j, a, 11)
    assert before.pending_uses and not before.complete and j.charges() == (3, 7)
    item = bill(j)
    for wrong in (
        edit(item, reservation="wrong"),
        edit(item, amount=1),
        edit(item, currency="other"),
        edit(item, agreement="other"),
        edit(item, commission="a" * 64),
    ):
        with pytest.raises(Refused, match="wrong_settlement"):
            e.settle(j, wrong, expected=j.revision)
    j = e.settle(j, item, expected=j.revision)
    assert j.charges() == (10, 0) and e.settle(j, item, expected=j.revision) is j
    with pytest.raises(Refused):
        e.settle(j, edit(item, receipt="duplicate"), expected=j.revision)
    view = e.inspect(j, a, 11)
    assert view.complete and not view.signed
    target = Delivery.of(view.deliverable["report"])
    j = e.sign(
        j, Signoff(target=target, receipt="received"), a, 11, expected=j.revision
    )
    assert e.inspect(j, a, 11).signed
    return e, j, a


def test_execution_with_approval_recheck_recovery_and_delivery():
    complete()


def test_actual_grant_for_each_top_level_call_and_live_budget():
    e, j, a = enter(*comparison(), {"measure": 7, "subtract": 4})
    right = next(
        t.entitlement for t in j.commission.terms if t.method.method == "measure"
    )
    for forbidden in (
        edit(right, registration="other"),
        edit(right, kind="included", agreement=None),
    ):
        assert not e.inspect(j, alter(a, "measure", entitlement=forbidden), 11).ready
    for missing in ("collection", "reservation"):
        v = e.inspect(j, alter(a, "measure", **{missing: None}), 11)
        assert not v.ready and missing + "_pending" in v.waiting.values()
    collision = alter(
        alter(a, "measure", reservation="same"), "subtract", reservation="same"
    )
    assert not e.inspect(j, collision, 11).ready
    assert not e.inspect(j, edit(a, capacity=edit(a.capacity, cost=8)), 11).ready
    with pytest.raises(Refused, match="plan_budget"):
        enter(*comparison(), {"measure": 7}, limit=12)


def test_nested_expert_uses_package_under_exact_parent_and_reconciles_late():
    parent, child = fleet().methods
    run, cat = sample(
        (parent,),
        parent.inputs,
        parent.outputs,
        known=(roster("a", "b"),),
        extra=(child,),
        nested=((child, (parent.version, "read")),),
    )
    e, j, a = enter(run, cat, {"fleet": 9})
    leaf_use = a.methods[-1].use
    assert leaf_use.entitlement.kind == "included"
    denied = alter(a, child.version.method, parent="b" * 64)
    assert not e.inspect(j, denied, 11).ready
    for key in list(e.inspect(j, a, 11).ready):
        j, d = e.dispatch(j, key, a, 11, expected=j.revision)
        assert len(d.methods) == 3
    assert len(j.dispatches) == 2
    assert j.charges() == (0, 9 + sum(d.invocation.reserve for d in j.dispatches))
    j = e.control(j, Control(action="stop", receipt="stop"), expected=j.revision)
    release = edit(bill(j), outcome="released", amount=0)
    with pytest.raises(Refused, match="use_still_pending"):
        e.settle(j, release, expected=j.revision)
    for d in j.dispatches:
        r = edit(success(d.invocation), outcome="no_effect", artifact=None, charge=0)
        j = e.record(j, r, expected=j.revision)
    assert j.charges() == (0, 9)
    assert e.settle(j, release, expected=j.revision).charges() == (0, 0)


def test_direct_loop_reserves_once_and_blocks_replacement_reservation():
    x, y = role("order"), role("count")
    batch = Batch(identity="device", minimum=1, maximum=3)
    run, cat = sample(
        (leaf("read", y, x),),
        (edit(x, batch=batch),),
        (edit(y, batch=batch),),
        known=(roster("a", "b"),),
    )
    e, j, a = enter(run, cat, {"read": 5}, limit=9)
    actions = list(e.inspect(j, a, 11).ready)
    assert len(actions) == 2
    j, _ = e.dispatch(j, actions[0], a, 11, expected=j.revision)
    assert not e.inspect(j, alter(a, "read", reservation="new"), 11).ready
    j, _ = e.dispatch(j, actions[1], a, 11, expected=j.revision)
    assert j.charges() == (0, 9)


def test_exclusive_branches_budget_only_one_use_and_require_confirmed_selector():
    y = role("report")
    selector = edit(role("type"), scalar=Scalar(kind="text", choices=("A", "B")))
    one, two = leaf("first", y), leaf("second", y)
    rule = CaseRule(
        output=y.key,
        selector=selector.key,
        cases=(("A", one.version), ("B", two.version)),
    )
    run, cat = sample((one, two), (selector,), (y,), rules=(rule,))
    extra = (Input(receipt="provided", value=value("type", "A")),)
    e, j, a = enter(run, cat, {"first": 8, "second": 10}, limit=12, extra=extra)
    key, inv = next(iter(e.inspect(j, a, 11).ready.items()))
    assert inv.method == one.version
    j, _ = e.dispatch(j, key, a, 11, expected=j.revision)
    assert j.charges() == (0, 10)
    with pytest.raises(Refused, match="plan_budget"):
        enter(run, cat, {"first": 8, "second": 10}, limit=11, extra=extra)


def test_an_independent_grant_cannot_be_substituted_for_a_missing_package_grant():
    parent, child = fleet().methods
    run, cat = sample(
        (parent, child), parent.inputs, parent.outputs, known=(roster("a", "b"),)
    )
    # Insist on this version even though the standalone leaf could be looped.
    from app.domain.instant.intake import specialize
    from app.domain.planning.approach import Brief, Outline, Purpose, propose

    d, _ = specialize(run.order)
    request = Brief(
        operation=run.operation,
        draft=d.fingerprint(),
        order=run.order.fingerprint(),
        vocabulary=cat.vocabulary.fingerprint(),
        templates=(),
        versions=(parent.version,),
    )
    reply = Outline(
        outputs=(Purpose(key="count", why="需要完整核验", provider=parent.version),)
    )
    p = propose(
        d,
        cat.vocabulary,
        request,
        request.fingerprint(),
        reply.model_dump_json().encode(),
    )
    assert plan(edit(run, advice=advice(p)), cat).state == "restricted"


def test_fact_expiry_after_confirmation_stops_new_work_but_keeps_original_effects():
    e, j, a = enter(*comparison(), bind=False)
    item = Input(value=value("raw", 73156), receipt="local-0")
    with pytest.raises(Refused, match="fact_expired"):
        e.supply(j, item, a, 100, expected=j.revision)
    j = e.supply(j, item, a, 99, expected=j.revision)
    action = next(iter(e.inspect(j, a, 99).ready))
    with pytest.raises(Refused, match="not_ready"):
        e.dispatch(j, action, a, 100, expected=j.revision)
    j, d = e.dispatch(j, action, a, 99, expected=j.revision)
    view = e.inspect(j, a, 100)
    assert view.waiting == {"root": "fact_expired"} and view.outstanding == (action,)
    j = e.record(j, success(d.invocation, charge=1), expected=j.revision)
    assert j.charges() == (1, 0) and not e.inspect(j, a, 100).outstanding


def test_adoption_rechecks_seen_graph_without_searching_again():
    run, cat = comparison()
    selected = plan(run, cat)
    receipt = Adoption(
        owner=run.order.owner,
        operation=run.operation,
        seen=selected.fingerprint(),
        receipt="own",
    )
    other = leaf("later", role("report"), role("raw"))
    grant = edit(
        cat.grants[0],
        method=other.version,
        receipt="new",
        registration="extra",
        use="direct",
    )
    current = edit(
        cat, methods=(*cat.methods, other), grants=(*cat.grants, grant), checked_at=22
    )
    assert plan(run, current).state == "direct"
    actual = adopt(run, selected, receipt, current)
    assert actual.routes == selected.routes and len(actual.routes) == 3
    altered = edit(
        selected,
        result=edit(
            selected.result, changes=edit(selected.result.changes, procedure=())
        ),
    )
    with pytest.raises(Refused, match="changed_choice"):
        adopt(run, altered, edit(receipt, seen=altered.fingerprint()), current)
