"""Pin one reviewed choice. Persistence, identity and the CAS belong to KnowBench."""

from app.domain.execution.admission import Plan, Preparation, Refused
from app.domain.execution.records import Input
from app.domain.execution.rights import StepTerms
from app.domain.method_contract.model import Closed, Definition, Digest, Key, distinct
from app.domain.method_contract.values import verify_value
from app.domain.planning.catalog import Catalog

from .strategy import Recommendation, Round, plan


class Adoption(Closed, frozen=True):
    owner: Key
    operation: Key
    seen: Digest
    receipt: Key


def _definition(proposed: Recommendation) -> Definition:
    r = proposed.result
    if (
        proposed.state != "review"
        or not r
        or not r.changes
        or not r.changes.definition
        or not r.demand
    ):
        raise Refused("not_executable")
    return r.changes.definition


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
    definition = _definition(proposed)
    # Fresh checks may have a later timestamp. Neither the chosen implementation
    # nor its registration or use may change under the original decision.
    fresh = plan(run, current)
    if _definition(fresh) != definition or fresh.routes != proposed.routes:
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
