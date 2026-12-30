"""Pin one reviewed choice. Persistence, identity and the CAS belong to KnowBench."""

from app.domain.execution.admission import Plan, Preparation, Refused
from app.domain.execution.records import Input
from app.domain.execution.rights import StepTerms
from app.domain.method_contract.model import Closed, Digest, Key, distinct
from app.domain.method_contract.review import Rejected
from app.domain.method_contract.values import verify_value
from app.domain.planning.catalog import Catalog
from app.domain.planning.graph import check_draft

from .intake import specialize
from .strategy import Recommendation, Round, blocked, registrations_for, task_index


class Adoption(Closed, frozen=True):
    owner: Key
    operation: Key
    seen: Digest
    receipt: Key


def adopt(
    run: Round, proposed: Recommendation, decision: Adoption, current: Catalog
) -> Plan:
    """Reject revised instructions, stale choices and revoked composition rights."""
    order = run.order
    if (
        decision.owner != order.owner
        or decision.operation != run.operation
        or decision.seen != proposed.fingerprint()
        or proposed.operation != run.fingerprint()
    ):
        raise Refused("stale_adoption")
    # Recheck only the graph the owner saw. New alternatives neither start a
    # second search nor silently replace a still valid choice.
    result = proposed.result
    if (
        proposed.state != "review"
        or not result
        or result.state != "suggested"
        or not result.changes
        or not result.changes.definition
        or not result.demand
        or not current.complete
        or blocked(run, current)
    ):
        raise Refused("not_executable")
    changes = result.changes
    definition = result.changes.definition
    d, fixed = specialize(order)
    index = task_index(run, current, d, fixed)
    try:
        demand = check_draft(index, definition)
    except Rejected as exc:
        raise Refused("changed_choice") from exc
    root = next(m for m in definition.methods if m.version == definition.root)
    if (
        index.basis != result.draft
        or changes.goal != d.goal
        or root.calls != changes.procedure
        or root.exports != changes.exports
        or demand != result.demand
        or not proposed.routes
        or registrations_for(index, root.calls) != proposed.routes
    ):
        raise Refused("changed_choice")
    return Plan(
        schema_version="sunmoon.instant.1",
        commission=order.identity,
        owner=order.owner,
        beneficiary=order.request.author,
        revision=order.revision,
        order=order.fingerprint(),
        proposal=decision.seen,
        adoption=decision.receipt,
        definition=definition,
        routes=proposed.routes,
        facts_until=min((f.expires for f in order.facts), default=None),
        facts=tuple(
            (f.value.key, Input(receipt=f.receipt, value=f.value).fingerprint())
            for f in order.facts
        ),
    )


def prepare(
    adopted: Plan,
    *,
    current_order: str,
    revision: str,
    terms: tuple[StepTerms, ...],
    inputs: tuple[Input, ...],
    limit: int,
) -> Preparation:
    if adopted.order != current_order:
        raise Refused("changed_order")
    distinct(tuple(i.receipt for i in inputs))
    ports = {
        p.key: p
        for m in adopted.definition.methods
        if m.version == adopted.definition.root
        for p in m.inputs
    }
    for item in inputs:
        if item.value.key not in ports:
            raise Refused("unexpected_input")
        verify_value(ports[item.value.key], item.value, origin=True)
    preview = Preparation(
        plan=adopted.fingerprint(),
        revision=revision,
        terms=terms,
        inputs=tuple((i.value.key, i.fingerprint()) for i in inputs),
        limit=limit,
    )
    preview.check(adopted)
    return preview
