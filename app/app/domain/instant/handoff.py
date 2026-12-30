"""Preview and confirm a reusable problem statement. Only Seed may leave KnowBench."""

from dataclasses import dataclass

from app.domain.execution.admission import Plan, Refused
from app.domain.execution.engine import Engine
from app.domain.execution.records import Access, Journal
from app.domain.method_contract.model import Closed, Digest, Key, Term
from app.domain.planning.seed import Seed, receive

from .strategy import Recommendation, Round


@dataclass(frozen=True)
class DeliveryEvidence:
    adopted: Plan
    engine: Engine
    journal: Journal
    access: Access
    now: int

    def verify(self, run: Round, choice: Recommendation) -> None:
        if (
            self.adopted.order != run.order.fingerprint()
            or self.adopted.proposal != choice.fingerprint()
            or self.engine.pin != self.adopted.fingerprint()
            or not self.engine.order
            or not self.engine.inspect(self.journal, self.access, self.now).signed
        ):
            raise Refused("delivery_not_proven")


class Preview(Closed, frozen=True):
    """Local identity for deduplication. Only the reviewed content is portable."""

    source: Digest
    choice: Digest
    owner: Key
    content: Seed


class Consent(Closed, frozen=True):
    actor: Key
    seen: Digest
    receipt: Key


def preview(
    run: Round,
    choice: Recommendation,
    permitted: frozenset[Term],
    delivery: DeliveryEvidence | None = None,
) -> Preview:
    """Use the original trusted result. A lookup must never restart planning."""
    r = choice.result
    if not r or choice.operation != run.fingerprint():
        raise Refused("wrong_transfer_source")
    if choice.state == "review" and delivery:
        delivery.verify(run, choice)
        basis = "delivered"
    elif choice.state in ("gap", "no_route") and not delivery and r.gaps:
        basis = "uncovered"
    else:
        raise Refused("transfer_unavailable")
    request = run.order.request
    # Start from the original requirements, never the specialized shape, selector,
    # private labels, access grants, catalog versions, examples or diagnosis text.
    content = Seed(
        schema_version="sunmoon.seed.1",
        basis=basis,
        inputs=tuple(p.meaning.terms for p in request.inputs),
        outputs=tuple(p.meaning.terms for p in request.outputs),
        unresolved=tuple(g.goal.meaning.terms for g in r.gaps),
        hints=tuple(dict.fromkeys(r.hints)),
    )
    receive(content.model_dump_json().encode(), permitted)
    return Preview(
        source=run.fingerprint(),
        choice=choice.fingerprint(),
        owner=run.order.owner,
        content=content,
    )


def confirm(
    run: Round,
    choice: Recommendation,
    permitted: frozenset[Term],
    consent: Consent,
    delivery: DeliveryEvidence | None = None,
) -> bytes:
    """Recheck current evidence at confirmation. Host CAS key is Preview.source."""
    current = preview(run, choice, permitted, delivery)
    if consent.actor != current.owner or consent.seen != current.fingerprint():
        raise Refused("stale_transfer_consent")
    return current.content.model_dump_json().encode()
