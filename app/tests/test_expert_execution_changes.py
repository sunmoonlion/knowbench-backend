"""A confirmed correction never grants another business action."""

import pytest
from commission_batches import approved, begin, roster, send
from commission_example import version

from app.domain.execution.changes import RECOMPUTE
from app.domain.execution.engine import Refused
from app.domain.execution.records import Amendment, Approval, Delivery, Input, Signoff
from app.domain.method_contract.values import Cell, Evidence


def editable(a):
    return a.model_copy(
        update={"may_amend": True, "recomputable": (version("ledger.reader"),)}
    )


def revise(v, identity, *, new=9, proof=None):
    return v.model_copy(
        update={
            "rows": tuple(
                row.model_copy(
                    update={
                        "cells": (Cell(value=new),),
                        "evidence": (proof,) if proof else (),
                    }
                )
                if row.identity == identity
                else row
                for row in v.rows
            )
        }
    )


def amendment(e, j, a, v, tag="change"):
    items = (Input(receipt=tag + ".input", value=v),)
    impact = e.preview(j, items, a, 2)
    return Amendment(
        receipt=tag, authorization=a.authorization, preview=impact, replacements=items
    )


def approve(e, j, a):
    ((action, inv),) = e.inspect(j, a, 2).approval.items()
    assert inv.approvals == (RECOMPUTE,)
    grant = Approval(
        receipt=action,
        action=action,
        rule=RECOMPUTE,
        authorization=a.authorization,
        expires=5,
    )
    return e.approve(j, grant, a, 2, expected=j.revision)


def signed_pair():
    e, j, a = begin("a", "b")
    a = editable(a)
    for k in "ab":
        j, v = approved(e, send(e, j, a, k), a)
    assert v.complete
    for k in ("a", "b", None):
        p = v.members["count", k] if k else v.deliverable["count"]
        s = Signoff(receipt="sign." + (k or "all"), target=Delivery.of(p))
        j = e.sign(j, s, a, 1, expected=j.revision)
    assert e.inspect(j, a, 1).signed
    return e, j, a


def test_only_consumers_of_the_changed_object_are_reconsidered():
    e, j, a = signed_pair()
    edit = amendment(e, j, a, revise(roster("a", "b"), "b"))
    signed = {
        line.signoffs[0]: line.disposition
        for line in edit.preview.lines
        if line.signoffs
    }
    assert signed == {"sign.a": "reuse", "sign.b": "decision", "sign.all": "decision"}
    assert edit.preview.available == 54 and edit.preview.additional == 10
    assert j.revision > 0 and len(j.dispatches) == 2
    j = e.amend(j, edit, a, 2, expected=j.revision)
    assert e.amend(j, edit, a, 2, expected=j.revision) == j
    j = e.restore(
        j.model_dump_json().encode(),
        expected_digest=j.fingerprint(),
        commission=j.commission,
    )
    v = e.inspect(j, a, 2)
    assert v.signed_members == {("count", "a")} and not v.signed
    assert not v.ready and not v.deliverable
    ((key, inv),) = v.approval.items()
    assert (
        inv.path == "root/read[b]"
        and inv.attempt == 2
        and inv.amendment == edit.fingerprint()
    )
    assert inv.arguments[0].value.rows[0].cells[0].value == 9
    with pytest.raises(Refused, match="not_ready"):
        e.dispatch(j, key, a, 2, expected=j.revision)
    j = approve(e, j, a)
    assert not e.inspect(j, a, 5).ready
    assert not e.inspect(j, a.model_copy(update={"recomputable": ()}), 2).ready
    j, v = approved(e, send(e, j, a, "b"), a)
    assert v.complete and not v.signed and v.signed_members == {("count", "a")}
    assert (
        v.paid == 9
        and v.reserved == 0
        and len(j.dispatches) == 3
        and len(j.signoffs) == 3
    )
    assert j.signoffs[1].target != Delivery.of(v.members["count", "b"])
    assert j.signoffs[2].target != Delivery.of(v.deliverable["count"])
    with pytest.raises(Refused, match="not_deliverable"):
        e.sign(j, j.signoffs[1], a, 2, expected=j.revision)
    again = amendment(e, j, a, revise(roster("a", "b"), "b", new=11), "next")
    assert any(line.reason == "attempt_limit" for line in again.preview.lines)
    j = e.amend(j, again, a, 2, expected=j.revision)
    assert e.inspect(j, a, 2).waiting["root/read[b]"] == "attempt_limit"


def test_same_number_new_evidence_and_list_order_have_different_impacts():
    e, j, a = signed_pair()
    fact = Evidence(kind="source", source=version("ledger"), location="appendix")
    edit = amendment(e, j, a, revise(roster("a", "b"), "b", new=7, proof=fact))
    assert edit.preview.additional == 10
    reordered = amendment(e, j, a, roster("b", "a"))
    assert reordered.preview.additional == 0
    j = e.amend(j, reordered, a, 2, expected=j.revision)
    v = e.inspect(j, a, 2)
    assert len(v.signed_members) == 2 and not v.deliverable
    j, v = approved(e, j, a)
    assert v.complete and not v.signed and len(j.dispatches) == 2
    assert [r.identity for r in v.deliverable["count"].examination.value.rows] == [
        "b",
        "a",
    ]


def test_stale_preview_privilege_change_and_budget_cannot_be_bypassed():
    e, j, a = signed_pair()
    v = revise(roster("a", "b"), "a")
    edit = amendment(e, j, a, v)
    with pytest.raises(Refused, match="amendment_forbidden"):
        amendment(e, j, a.model_copy(update={"may_amend": False}), v)
    with pytest.raises(Refused, match="stale_preview"):
        e.amend(j, edit, a, 100, expected=j.revision)
    short = a.model_copy(
        update={"capacity": a.capacity.model_copy(update={"cost": 15})}
    )
    with pytest.raises(Refused, match="stale_preview"):
        e.amend(j, edit, short, 2, expected=j.revision)
    with pytest.raises(Refused, match="stale_preview"):
        other = amendment(e, j, a, revise(v, "b"))
        e.amend(
            j,
            edit.model_copy(update={"replacements": other.replacements}),
            a,
            2,
            expected=j.revision,
        )
    j = e.amend(j, amendment(e, j, short, v), short, 2, expected=j.revision)
    view = e.inspect(j, short, 2)
    assert (
        not view.approval
        and not view.ready
        and view.waiting["root/read[a]"] == "budget"
    )


def test_unknown_effect_blocks_a_change_even_without_a_returned_value():
    e, j, a = begin("a")
    a = editable(a)
    j = send(e, j, a, "a", "unknown")
    edit = amendment(e, j, a, revise(roster("a"), "a"))
    assert edit.preview.unresolved == (j.receipts[0].action,)
    with pytest.raises(Refused, match="reconcile_original"):
        e.amend(j, edit, a, 2, expected=j.revision)
    assert e.inspect(j, a, 2).outstanding == (j.receipts[0].action,)
    assert len(j.dispatches) == 1


def test_later_grant_cannot_make_a_past_external_effect_repeatable():
    e, j, a = begin("a")
    j, v = approved(e, send(e, j, a, "a"), a)
    a = editable(a)
    edit = amendment(e, j, a, revise(roster("a"), "a"))
    assert edit.preview.lines[0].reason == "effect_not_repeatable"
    j = e.amend(j, edit, a, 2, expected=j.revision)
    view = e.inspect(j, a, 2)
    assert not view.approval and not view.ready
    assert view.waiting["root/read[a]"] == "effect_not_repeatable"


def test_new_object_is_quoted_and_requires_a_fresh_decision():
    e, j, a = signed_pair()
    edit = amendment(e, j, a, roster("a", "b", "c"))
    assert edit.preview.additional == 10
    ((line),) = (line for line in edit.preview.lines if line.kind == "new_action")
    assert line.path == "root/read[c]" and line.disposition == "decision"
    j = e.amend(j, edit, a, 2, expected=j.revision)
    v = e.inspect(j, a, 2)
    assert len(v.signed_members) == 2 and not v.ready and len(v.approval) == 1
    assert len(j.dispatches) == 2
