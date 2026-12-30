"""A single deterministic pass over an admitted task. No embedded model loop."""

from typing import Literal

from pydantic import Field

from app.domain.execution.admission import Step
from app.domain.method_contract.model import Closed, Digest, Key, Version
from app.domain.planning.approach import Proposal, TaskBasis
from app.domain.planning.catalog import Catalog, Index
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


class Round(Closed, frozen=True):
    """One operation id and at most one authorized proposal, fixed by the host."""

    operation: Key
    order: Order
    budget: Budget
    proposal: Proposal | None = None
    selections: tuple[SourceDecision, ...] = Field(default=(), max_length=1024)


class Recommendation(Closed, frozen=True):
    operation: Digest
    state: Disposition
    direct: tuple[Direct, ...] = ()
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


def plan(run: Round, catalog: Catalog) -> Recommendation:
    order = run.order
    operation = run.fingerprint()

    def stop(state: Disposition) -> Recommendation:
        return Recommendation(operation=operation, state=state)

    pending = {p.reason for p in order.pending}
    if pending.intersection(("unknown", "unavailable")):
        return stop("recover")
    if "permission" in pending or any(
        f.expires <= catalog.checked_at for f in order.facts
    ):
        return stop("restricted")
    if "balance" in pending:
        return stop("budget")
    if "material" in pending:
        return stop("material")
    d, fixed = specialize(order)
    if d.version in {m.version for m in catalog.methods}:
        raise ValueError("plan_shadows_registered_method")
    if not fixed:
        options, limited = direct(d, catalog, run.budget.window)
        if options:
            return Recommendation(operation=operation, state="direct", direct=options)
        if limited:
            return stop("limit")
    if not catalog.complete:
        return stop("incomplete")
    if d.instructions and not run.proposal:
        return stop("outline")
    if run.proposal and run.proposal.request.operation != run.operation:
        raise ValueError("wrong_planning_operation")
    basis = TaskBasis(order=order.fingerprint(), fixed=fixed, proposal=run.proposal)
    index = Index(d, catalog, window=run.budget.window, task=basis)
    result = Search(index, run.budget, (), run.selections).run()
    changes = result.changes
    if result.state != "suggested" or not changes or not changes.definition:
        return Recommendation(operation=operation, state=_reason(result), result=result)
    registrations: dict[Version, set[str]] = {}
    for g in catalog.grants:
        if not g.via and g.registration and g.applies(d, catalog.checked_at):
            registrations.setdefault(g.method, set()).add(g.registration)
    routes = []
    for call in changes.procedure:
        receipts = registrations.get(call.method, set())
        if len(receipts) != 1:
            return stop("restricted")
        routes.append(
            Step(site=call.key, method=call.method, registration=next(iter(receipts)))
        )
    return Recommendation(
        operation=operation, state="review", result=result, routes=tuple(routes)
    )
