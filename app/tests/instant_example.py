"""Synthetic orders. Shared only by tests of the local strategy and executor."""

from commission_example import admitted, value, version

from app.domain.instant.intake import Fact, Order
from app.domain.instant.strategy import Advice, Round
from app.domain.method_contract.capacity import Capacity, Quota, resources
from app.domain.method_contract.model import (
    Check,
    Limits,
    Meaning,
    Port,
    Scalar,
    Term,
    Vocabulary,
)
from app.domain.planning.approach import Proposal
from app.domain.planning.catalog import Catalog, PlanningGrant
from app.domain.planning.draft import Draft
from app.domain.planning.search import Budget


def role(name):
    return Port(
        key=name,
        scalar=Scalar(kind="integer", floor=0),
        meaning=Meaning(terms=(Term(scope="demo", term_id=name, revision="1"),)),
    )


def leaf(name, out, *args, approvals=(), fee=2):
    base = admitted().methods[0]
    return base.model_copy(
        update=dict(
            version=version(name),
            tool=version(f"{name}.run"),
            inputs=args,
            outputs=(out,),
            checks=(Check(output=out.key, rule=version(name + ".check")),),
            rights=(
                base.rights[0].model_copy(
                    update={"resource": version(name + ".resource")}
                ),
            ),
            approvals=approvals,
            limits=Limits(currency="CNY", cost=fee),
            max_attempts=1,
            attempt_cost=None,
            correct_once=False,
        )
    )


def sample(
    methods,
    inputs,
    outputs,
    *,
    known=(),
    direct=(),
    extra=(),
    nested=(),
    rules=(),
    limit=100,
):
    draft = Draft(
        author="customer",
        composition="personal",
        purpose="audit",
        version=version("once"),
        goal="受限原话 - 仅委托人可查看",
        inputs=inputs,
        outputs=outputs,
        checks=tuple(
            Check(output=p.key, rule=version("delivery." + p.key)) for p in outputs
        ),
        cases=rules,
        limits=Limits(currency="CNY", cost=limit),
    )
    order = Order(
        identity="one",
        revision="edit.1",
        owner="operator",
        request=draft,
        facts=tuple(
            Fact(
                commission="one",
                revision="edit.1",
                beneficiary="customer",
                receipt=f"local-{i}",
                value=v,
                expires=100,
            )
            for i, v in enumerate(known)
        ),
    )
    all_methods = tuple(dict.fromkeys((*methods, *direct, *extra)))
    ports = (
        *inputs,
        *outputs,
        *(p for m in all_methods for p in (*m.inputs, *m.outputs)),
    )
    vocabulary = Vocabulary(
        revision="words",
        terms=tuple(dict.fromkeys(t for p in ports for t in p.meaning.terms)),
    )
    offers = [("direct", m, None) for m in direct] + [
        ("personal", m, None) for m in methods
    ]
    offers.extend(("personal", m, via) for m, via in nested)
    grants = tuple(
        PlanningGrant(
            beneficiary=draft.author,
            purpose=draft.purpose,
            receipt=f"permit.{i}",
            registration=m.version.method + ".registered",
            method=m.version,
            use=use,
            via=via,
        )
        for i, (use, m, via) in enumerate(offers)
    )
    catalog = Catalog(
        checked_at=10,
        revision="catalog",
        vocabulary=vocabulary,
        complete=True,
        methods=all_methods,
        grants=grants,
        capacity=Capacity(
            revision="capacity",
            currency="CNY",
            cost=1000,
            max_batch=100,
            attempts=100,
            quotas=tuple(
                Quota(resource=r, attempts=100)
                for r in resources(tuple(r for m in all_methods for r in m.rights))
            ),
        ),
    )
    return Round(order=order, operation="operation1", budget=Budget()), catalog


def comparison():
    raw, reference, summary, delta = map(role, ("raw", "baseline", "report", "delta"))
    return sample(
        (
            leaf("measure", reference, raw),
            leaf("subtract", delta, raw, reference),
            leaf("explain", summary, delta, approvals=("approve",)),
        ),
        (raw,),
        (summary,),
        known=(value("raw", 73156),),
    )


def adopted(run, cat):
    from app.domain.instant.adopt import Adoption, adopt
    from app.domain.instant.strategy import plan

    result = plan(run, cat)
    assert result.state == "review", result.result and result.result.gaps
    decision = Adoption(
        owner=run.order.owner,
        operation=run.operation,
        seen=result.fingerprint(),
        receipt="adopt",
    )
    return adopt(run, result, decision, cat)


def preview(run, plan, fees=None, *, extra=(), limit=100):
    from app.domain.execution.records import Input
    from app.domain.execution.rights import Entitlement, StepTerms
    from app.domain.instant.adopt import prepare

    terms = []
    for step in plan.routes:
        price = (fees or {}).get(step.method.method)
        right = Entitlement(
            kind="per_use" if price is not None else "own",
            registration=step.registration,
            reference="use." + step.site,
            agreement="agreement." + step.site if price is not None else None,
        )
        terms.append(
            StepTerms(
                site=step.site, method=step.method, entitlement=right, fee=price or 0
            )
        )
    given = (
        tuple(Input(receipt=f.receipt, value=f.value) for f in run.order.facts) + extra
    )
    return prepare(
        plan,
        current_order=run.order.fingerprint(),
        revision="prep",
        terms=tuple(terms),
        inputs=given,
        limit=limit,
    ), given


def enter(run, cat, fees=None, *, extra=(), limit=100, bind=True):
    from commission_example import uses

    from app.domain.execution.admission import Confirmed
    from app.domain.execution.engine import Engine
    from app.domain.execution.records import Access

    plan = adopted(run, cat)
    prep, items = preview(run, plan, fees, extra=extra, limit=limit)
    confirmation = Confirmed(
        preparation=prep, owner=plan.owner, seen=prep.fingerprint(), receipt="confirm"
    )
    e = Engine(plan.model_dump_json().encode(), authority=confirmation)
    c = e.order
    a = Access(
        capacity=cat.capacity,
        commission=c.identity,
        owner=c.owner,
        authorization="epoch",
        methods=uses(e, c),
        rights=e.root.rights,
        allowed_inputs=tuple(p.key for p in e.root.inputs),
        allowed_outputs=tuple(p.key for p in e.root.outputs),
        expires=200,
    )
    j = e.start(c)
    if bind:
        for item in items:
            j = e.supply(j, item, a, 11, expected=j.revision)
    return e, j, a


def advice(proposal: Proposal) -> Advice:
    return Advice(
        proposal=proposal,
        approved_request=proposal.request.fingerprint(),
        approval="approve.idea",
        receipt="model.usage",
        currency="CNY",
        limit=3,
        charge=1,
    )
