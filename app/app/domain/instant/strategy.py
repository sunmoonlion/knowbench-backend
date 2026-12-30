"""A single deterministic pass over an admitted task. No embedded model loop."""

from typing import Literal

from pydantic import Field

from app.domain.execution.admission import Step
from app.domain.method_contract.model import Call, Closed, Digest, Fee, Key, Version
from app.domain.planning.approach import Proposal, TaskBasis
from app.domain.planning.catalog import Catalog, Index
from app.domain.planning.draft import Draft
from app.domain.planning.search import Budget, Result, Search
from app.domain.planning.sources import SourceDecision

from .intake import Direct, Order, direct, specialize

type Disposition = Literal[
    "direct",
    "review",
    "outline",
    "clarify",
    "restricted",
    "material",
    "budget",
    "recover",
    "capacity",
    "incomplete",
    "limit",
    "no_route",
    "gap",
]


class Advice(Closed, frozen=True):
    """Single trusted planning authorization and receipt, never inferred from text."""

    proposal: Proposal
    approved_request: Digest
    approval: Key
    receipt: Key
    currency: Key
    limit: Fee
    charge: Fee | None


class Round(Closed, frozen=True):
    """One operation id and at most one authorized proposal, fixed by the host."""

    operation: Key
    order: Order
    budget: Budget
    advice: Advice | None = None
    selections: tuple[SourceDecision, ...] = Field(default=(), max_length=1024)


class Recommendation(Closed, frozen=True):
    operation: Digest
    state: Disposition
    direct: tuple[Direct, ...] = ()
    more_direct: bool = False
    result: Result | None = None
    routes: tuple[Step, ...] = ()


def _reason(result: Result) -> Disposition:
    reasons = {g.reason for g in result.gaps}
    if "restricted" in reasons or "dependency_not_granted" in reasons:
        return "restricted"
    if "unavailable" in reasons:
        return "recover"
    if "incomplete" in reasons:
        return "incomplete"
    if "cost" in reasons or "budget_capacity" in reasons:
        return "budget"
    if any(reason.endswith("_capacity") for reason in reasons):
        return "capacity"
    if result.state == "limited":
        return "limit"
    if result.state == "gap":
        return "gap"
    if reasons and reasons <= {"no_route", "missing"}:
        return "no_route"
    return "clarify"


def blocked(run: Round, catalog: Catalog) -> Disposition | None:
    order = run.order
    d = order.request
    pending = {p.reason for p in order.pending}
    if pending.intersection(("unknown", "unavailable")):
        return "recover"
    if "permission" in pending or any(
        f.expires <= catalog.checked_at for f in order.facts
    ):
        return "restricted"
    if "balance" in pending:
        return "budget"
    if "material" in pending:
        return "material"
    if d.version in {m.version for m in catalog.methods}:
        raise ValueError("plan_shadows_registered_method")
    if advice := run.advice:
        proposal = advice.proposal
        if (
            proposal.request.operation != run.operation
            or proposal.request.fingerprint() != advice.approved_request
        ):
            raise ValueError("wrong_planning_operation")
        if advice.charge is None:
            return "recover"
        if advice.charge > advice.limit or advice.currency != d.limits.currency:
            return "budget"
    return None


def task_index(
    run: Round, catalog: Catalog, d: Draft, fixed: tuple[tuple[str, Version], ...]
) -> Index:
    basis = TaskBasis(
        order=run.order.fingerprint(),
        fixed=fixed,
        proposal=run.advice.proposal if run.advice else None,
    )
    return Index(d, catalog, window=run.budget.window, task=basis)


def registrations_for(index: Index, calls: tuple[Call, ...]) -> tuple[Step, ...]:
    catalog = index.snapshot
    d = index.draft
    registrations: dict[Version, set[str]] = {}
    for g in catalog.grants:
        if not g.via and g.registration and g.applies(d, catalog.checked_at):
            registrations.setdefault(g.method, set()).add(g.registration)
    routes = []
    for call in calls:
        receipts = registrations.get(call.method, set())
        if len(receipts) != 1:
            return ()
        routes.append(
            Step(site=call.key, method=call.method, registration=next(iter(receipts)))
        )
    return tuple(routes)


def plan(run: Round, catalog: Catalog) -> Recommendation:
    order = run.order
    operation = run.fingerprint()

    def stop(state: Disposition) -> Recommendation:
        return Recommendation(operation=operation, state=state)

    if reason := blocked(run, catalog):
        return stop(reason)
    d, fixed = specialize(order)
    budget = run.budget
    if not fixed:
        scan = direct(d, catalog, budget)
        if scan.options:
            return Recommendation(
                operation=operation,
                state="direct",
                direct=scan.options,
                more_direct=scan.limited or not catalog.complete,
            )
        if (
            scan.limited
            or scan.examined >= budget.choices
            or scan.checks >= budget.source_checks
        ):
            return stop("limit")
        budget = budget.model_copy(
            update={
                "choices": budget.choices - scan.examined,
                "source_checks": budget.source_checks - scan.checks,
            }
        )
    if not catalog.complete:
        return stop("incomplete")
    if d.instructions and not run.advice:
        return stop("outline")
    index = task_index(run, catalog, d, fixed)
    result = Search(index, budget, (), run.selections).run()
    changes = result.changes
    if result.state != "suggested" or not changes or not changes.definition:
        return Recommendation(operation=operation, state=_reason(result), result=result)
    routes = registrations_for(index, changes.procedure)
    if not routes:
        return stop("restricted")
    return Recommendation(
        operation=operation, state="review", result=result, routes=routes
    )
