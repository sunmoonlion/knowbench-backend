"""Follow a correction through the inputs actually used by a cross-object statistic."""

import pytest
from commission_batches import approved, fleet, roster
from commission_example import candidate, start, success, supply, value, version

from app.domain.execution.changes import RECOMPUTE
from app.domain.execution.engine import Refused
from app.domain.execution.records import (
    Amendment,
    Approval,
    Carry,
    Delivery,
    Input,
    Signoff,
    Verdict,
)
from app.domain.method_contract.model import (
    Binding,
    Call,
    Check,
    Column,
    Limits,
    Route,
    Source,
)
from app.domain.method_contract.values import Cell, Evidence, Row


def link(name, step, port, field=None):
    return Binding(
        target=name, routes=(Route(source=Source(step=step, port=port, field=field)),)
    )


def comparison():
    d = fleet()
    parent, leaf = d.methods
    child = leaf.model_copy(update={"reusable": True})
    numeric = child.outputs[0]
    entries = parent.outputs[0]
    baseline = numeric.model_copy(update={"key": "average"})
    delta = numeric.model_copy(update={"key": "delta"})

    def statistic(name, args, out):
        return leaf.model_copy(
            update={
                "version": version(name),
                "tool": version(name + ".calc"),
                "inputs": args,
                "outputs": (out,),
                "checks": (Check(output=out.key, rule=version(name + ".check")),),
                "reusable": True,
            }
        )

    mean = statistic("mean", (entries,), baseline)
    compare = statistic("difference", (numeric, baseline), delta)
    root = parent.model_copy(
        update={
            "outputs": (entries, entries.model_copy(update={"key": "delta"})),
            "checks": (
                parent.checks[0].model_copy(update={"independent": True}),
                parent.checks[0].model_copy(update={"output": "delta"}),
            ),
            "limits": Limits(currency="CNY", cost=140),
            "calls": (
                *parent.calls,
                Call(
                    key="mean",
                    method=mean.version,
                    inputs=(link("count", "read", "count"),),
                ),
                Call(
                    key="compare",
                    method=compare.version,
                    each="count",
                    inputs=(
                        link("count", "read", "count"),
                        link("average", "mean", "average"),
                    ),
                ),
            ),
            "exports": (*parent.exports, link("delta", "compare", "delta")),
        }
    )
    return d.model_copy(update={"methods": (root, child, mean, compare)})


def calculate(inv):
    numbers = [r.cells[0].value for r in inv.arguments[0].value.rows]
    if inv.method.method == "mean":
        return value("average", sum(numbers) // len(numbers))
    if inv.method.method == "difference":
        return value(
            "delta", abs(numbers[0] - inv.arguments[1].value.rows[0].cells[0].value)
        )
    return value("count", numbers[0])


def step(e, j, a, *, verify_now=True):
    v = e.inspect(j, a, 2)
    if v.approval:
        assert not v.ready
        k = next(iter(v.approval))
        approve = Approval(
            receipt=k,
            action=k,
            rule=RECOMPUTE,
            authorization=a.authorization,
            expires=5,
        )
        j = e.approve(j, approve, a, 2, expected=j.revision)
    ((k, inv), *_) = e.inspect(j, a, 2).ready.items()
    j, issued = e.dispatch(j, k, a, 2, expected=j.revision)
    assert issued
    r = success(inv)
    j = e.record(j, r, expected=j.revision)
    j = candidate(e, j, r, calculate(inv))
    return approved(e, j, a) if verify_now else (j, e.inspect(j, a, 2))


def signed_comparison():
    d = comparison()
    e, j, a = start(d, limit=140)
    a = a.model_copy(
        update={
            "may_amend": True,
            "recomputable": tuple(m.tool for m in d.methods if m.tool),
        }
    )
    j = supply(e, j, a, roster("a", "b"))
    for _ in range(5):
        j, v = step(e, j, a)
    assert v.complete
    for output in ("count", "delta"):
        sign = Signoff(receipt=output, target=Delivery.of(v.members[output, "a"]))
        j = e.sign(j, sign, a, 2, expected=j.revision)
    return e, j, a


def test_other_company_report_stays_signed_while_its_comparison_changes():
    e, j, a = signed_comparison()
    first = roster("a", "b")
    corrected = first.model_copy(
        update={"rows": (first.rows[0], Row(identity="b", cells=(Cell(value=9),)))}
    )
    replacements = (Input(receipt="corrected", value=corrected),)
    preview = e.preview(j, replacements, a, 2)
    assert preview.additional == 40
    assert {
        line.path: line.disposition for line in preview.lines if line.kind == "action"
    } == {
        "root/read[a]": "reuse",
        "root/read[b]": "recalculate",
        "root/mean": "recalculate",
        "root/compare[a]": "recalculate",
        "root/compare[b]": "recalculate",
    }
    assert {
        line.output: line.disposition for line in preview.lines if line.signoffs
    } == {"count": "reuse", "delta": "decision"}
    edit = Amendment(
        receipt="change",
        authorization=a.authorization,
        preview=preview,
        replacements=replacements,
    )
    j = e.amend(j, edit, a, 2, expected=j.revision)
    assert e.inspect(j, a, 2).signed_members == {("count", "a")}
    for _ in range(4):
        j = e.restore(
            j.model_dump_json().encode(),
            expected_digest=j.fingerprint(),
            commission=j.commission,
        )
        j, v = step(e, j, a)
    assert v.complete and v.paid == 27 and v.signed_members == {("count", "a")}
    assert v.members["delta", "a"].examination.value.rows[0].cells[0].value == 1


def test_unused_column_in_same_record_is_not_a_dependency():
    d = fleet()
    parent, child = d.methods
    col = parent.inputs[0]
    record = col.model_copy(
        update={
            "scalar": None,
            "columns": tuple(
                Column(key=k, meaning=col.meaning, scalar=col.scalar)
                for k in ("used", "unused")
            ),
        }
    )
    call = parent.calls[0].model_copy(
        update={"inputs": (link("order", None, "order", "used"),)}
    )
    root = parent.model_copy(update={"inputs": (record,), "calls": (call,)})
    e, j, a = start(d.model_copy(update={"methods": (root, child)}))
    a = a.model_copy(update={"may_amend": True, "recomputable": (child.tool,)})

    def row(n):
        return roster("a").model_copy(
            update={
                "rows": (
                    Row(
                        identity="a",
                        cells=(
                            Cell(column="used", value=5),
                            Cell(column="unused", value=n),
                        ),
                    ),
                )
            }
        )

    j = supply(e, j, a, row(1))
    j, v = step(e, j, a)
    assert v.complete
    items = (Input(receipt="new", value=row(2)),)
    preview = e.preview(j, items, a, 2)
    assert all(line.disposition == "reuse" for line in preview.lines)
    edit = Amendment(
        receipt="edit",
        preview=preview,
        authorization=a.authorization,
        replacements=items,
    )
    j = e.amend(j, edit, a, 2, expected=j.revision)
    assert e.inspect(j, a, 2).deliverable == v.deliverable


@pytest.mark.parametrize("changed", [False, True])
def test_recertified_statistic_can_stop_propagation_only_at_the_proved_use(changed):
    e, j, a = signed_comparison()
    actions = {d.invocation.path: d.invocation.fingerprint() for d in j.dispatches}
    previous = next(
        p.fingerprint() for p in j.products if p.examination.path == "root/mean"
    )
    original = roster("a", "b")
    b = Row(
        identity="b",
        cells=(Cell(value=9 if changed else 7),),
        evidence=(
            Evidence(kind="report", source=version("corrected"), location="table"),
        ),
    )
    items = (
        Input(
            receipt="revision",
            value=original.model_copy(update={"rows": (original.rows[0], b)}),
        ),
    )
    edit = Amendment(
        receipt="replace",
        preview=e.preview(j, items, a, 2),
        authorization=a.authorization,
        replacements=items,
    )
    j = e.amend(j, edit, a, 2, expected=j.revision)
    j, v = step(e, j, a)
    j, v = step(e, j, a, verify_now=False)
    ((key, check),) = v.checks.items()
    assert check.path == "root/mean"
    consumer = actions["root/compare[a]"]
    proof = Carry(
        consumer=consumer,
        previous=previous,
        evidence="c" * 64,
        authorization=a.authorization,
    )
    assessment = Verdict(
        receipt=key,
        examination=key,
        rule=check.rule,
        evidence="e" * 64,
        permitted=("bind", "branch", "return", "deliver"),
        expires=50,
        carry=(proof,),
    )
    for bad in (
        {"consumer": actions["root/read[b]"]},
        {"authorization": "elsewhere"},
        {"previous": "a" * 64},
    ):
        wrong = assessment.model_copy(update={"carry": (proof.model_copy(update=bad),)})
        with pytest.raises(Refused, match="invalid_reuse"):
            e.assess(j, wrong, a, 2, expected=j.revision)
    if changed:
        with pytest.raises(Refused, match="invalid_reuse"):
            e.assess(j, assessment, a, 2, expected=j.revision)
        return
    j = e.assess(j, assessment, a, 2, expected=j.revision)
    v = e.inspect(j, a, 2)
    assert set(v.reused) == {consumer}
    assert {i.path for i in v.approval.values()} == {"root/compare[b]"}
    assert ("delta", "a") in v.signed_members
    revoked = e.inspect(j, a.model_copy(update={"revoked_products": (previous,)}), 2)
    assert not revoked.reused and ("delta", "a") not in revoked.signed_members
    j, v = step(e, j, a)
    assert v.complete and v.paid == 24 and len(j.dispatches) == 8
    # The retained result depends on the recertifying evidence for future changes.
    next_items = (Input(receipt="edit2", value=original),)
    impact = e.preview(j, next_items, a, 3)
    change = next(line for line in impact.lines if line.original == consumer)
    assert change.disposition == "recalculate"
