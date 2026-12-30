import pytest
from commission_batches import roster
from commission_example import value, version
from instant_example import advice, comparison, leaf, role, sample

from app.domain.instant.intake import Order, Pending, specialize
from app.domain.instant.strategy import plan
from app.domain.method_contract.model import Batch, Scalar
from app.domain.planning.approach import Brief, Outline, Prerequisite, Purpose, propose
from app.domain.planning.draft import CaseRule, Instruction
from app.domain.planning.search import Budget


def test_whole_direct_version_precedes_planning_but_never_mixes_direct_grants():
    a, b = role("a"), role("b")
    one, two = leaf("one", a), leaf("two", b)
    direct = leaf("both", a)
    run, cat = sample((one, two), (), (a,), direct=(direct,))
    choice = plan(run, cat)
    assert choice.state == "direct" and not choice.result and not choice.routes
    assert choice.direct[0].method == direct.version
    run, cat = sample((), (), (a, b), direct=(one, two))
    result = plan(run, cat)
    assert result.state == "no_route" and not result.direct and not result.routes
    assert result.result.examined == 0 and not result.result.questions
    run, cat = sample((one, two), (), (a, b), direct=(one, two))
    assert len(plan(run, cat).routes) == 2


@pytest.mark.parametrize(
    "change",
    [
        {"expires": 10},
        {"registration": None},
        {"beneficiary": "another"},
        {"purpose": "different"},
        {"use": "comparison"},
    ],
)
def test_no_spurious_direct_or_composition_permission(change):
    a = role("a")
    run, cat = sample((), (), (a,), direct=(leaf("one", a),))
    invalid = cat.grants[0].model_copy(update=change)
    assert plan(run, cat.model_copy(update={"grants": (invalid,)})).state == "no_route"


def test_same_number_is_pinned_only_in_the_current_order():
    x, y = role("samples"), role("score")
    bounded = x.model_copy(
        update={"scalar": Scalar(kind="integer", floor=3, ceiling=5)}
    )
    m = leaf("small", y, bounded)
    run, cat = sample((m,), (x,), (y,), known=(value(x.key, 4),))
    selected = plan(run, cat)
    assert selected.state == "review"
    assert selected.result.changes.definition.methods[0].inputs[0].scalar.floor == 4
    assert x.scalar.floor == 0 and run.order.request.inputs == (x,)
    for vals in ((), (value(x.key, 7),)):
        other, scope = sample((m,), (x,), (y,), known=vals)
        assert plan(other, scope).state == "no_route"
    with pytest.raises(ValueError, match="foreign_order_fact"):
        Order.model_validate({**run.order.model_dump(), "identity": "second"})


def test_actual_batch_reduces_work_and_limit_not_official_capacity():
    x, y = role("order"), role("count")
    batch = Batch(identity="device", minimum=1, maximum=12)
    args = (x.model_copy(update={"batch": batch}),)
    outputs = (y.model_copy(update={"batch": batch}),)
    run, cat = sample(
        (leaf("scan", y, x, fee=5),), args, outputs, known=(roster("a", "b"),), limit=10
    )
    proof = plan(run, cat)
    assert proof.state == "review" and proof.result.demand.size.cost == 10
    no_facts = run.order.model_copy(update={"facts": ()})
    assert plan(run.model_copy(update={"order": no_facts}), cat).state == "budget"


def test_known_case_selects_only_authorized_branch_unknown_requires_both():
    x, y = role("source"), role("count")
    selector = role("type").model_copy(
        update={"scalar": Scalar(kind="text", choices=("A", "B"))}
    )
    method = leaf("read", y, x)
    choices = (
        CaseRule(
            output=y.key,
            selector=selector.key,
            cases=(("A", method.version), ("B", version("other"))),
        ),
    )
    run, cat = sample(
        (method,), (x, selector), (y,), rules=choices, known=(value("type", "A"),)
    )
    assert plan(run, cat).state == "review"
    partial = run.order.model_copy(update={"facts": ()})
    assert plan(run.model_copy(update={"order": partial}), cat).state == "restricted"


def test_one_order_one_proposal_and_no_automatic_rewrite():
    run, cat = comparison()
    order = run.order
    change = order.request.model_copy(
        update={"instructions": (Instruction(key="mandatory", text="要独立算差异"),)}
    )
    order = order.model_copy(update={"request": change})
    run = run.model_copy(update={"order": order})
    assert plan(run, cat).state == "outline"
    current, _ = specialize(order)
    part = role("delta")
    brief = Brief(
        operation=run.operation,
        draft=current.fingerprint(),
        order=order.fingerprint(),
        vocabulary=cat.vocabulary.fingerprint(),
        templates=(part,),
    )
    outline = Outline(
        outputs=(Purpose(key="report", why="解释原因"),),
        requirements=(
            Prerequisite(
                key="independent",
                why="先计算",
                consumer="report",
                passages=("mandatory",),
                template=part.fingerprint(),
            ),
        ),
    )
    idea = propose(
        current,
        cat.vocabulary,
        brief,
        brief.fingerprint(),
        outline.model_dump_json().encode(),
    )
    run = run.model_copy(update={"advice": advice(idea)})
    assert plan(run, cat).state == "review"
    with pytest.raises(ValueError, match="wrong_planning_operation"):
        plan(run.model_copy(update={"operation": "other"}), cat)
    for charge, state in [(None, "recover"), (4, "budget")]:
        other = run.advice.model_copy(update={"charge": charge})
        assert plan(run.model_copy(update={"advice": other}), cat).state == state
    changed = order.model_copy(update={"revision": "edit.2", "facts": ()})
    new_brief = brief.model_copy(update={"draft": changed.request.fingerprint()})
    with pytest.raises(ValueError, match="invalid_task_scope"):
        plan(
            run.model_copy(
                update={
                    "order": changed,
                    "advice": advice(idea.model_copy(update={"request": new_brief})),
                }
            ),
            cat,
        )
    short = plan(run.model_copy(update={"budget": Budget(waves=1)}), cat)
    assert short.state == "limit" and not short.result.questions


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("permission", "restricted"),
        ("material", "material"),
        ("balance", "budget"),
        ("unknown", "recover"),
        ("unavailable", "recover"),
    ],
)
def test_original_matter_not_a_capability_gap(reason, expected):
    run, cat = comparison()
    order = run.order.model_copy(
        update={"pending": (Pending(reason=reason, reference="original"),)}
    )
    assert plan(run.model_copy(update={"order": order}), cat).state == expected
    assert plan(run, cat.model_copy(update={"checked_at": 100})).state == "restricted"
    assert plan(run, cat.model_copy(update={"complete": False})).state == "incomplete"


def test_direct_scan_and_composition_share_one_bound():
    x, y = role("raw"), role("report")
    run, cat = sample(
        (leaf("possible", y, x),), (x,), (y,), direct=(leaf("irrelevant", x),)
    )
    assert plan(run, cat).state == "review"
    for tiny in (Budget(choices=1), Budget(source_checks=1)):
        assert plan(run.model_copy(update={"budget": tiny}), cat).state == "limit"
    run, cat = sample((), (x,), (y,), direct=(leaf("one", y, x), leaf("another", y, x)))
    assert plan(run.model_copy(update={"budget": Budget(window=1)}), cat).more_direct
    assert plan(run, cat.model_copy(update={"complete": False})).more_direct
    assert not plan(run, cat).more_direct
