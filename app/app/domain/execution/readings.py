"""An actual reference must be pinned and still usable on this commission."""

from app.domain.method_contract.model import Method, Port, ReadingPolicy
from app.domain.method_contract.values import Evidence, Value

from .editions import (
    CatalogReply,
    Edition,
    ReadGrant,
    Reading,
    ReadRequest,
    ReadUse,
    Unavailable,
    select,
)
from .records import Access, Invocation, Journal
from .rights import Authority


def _grant(
    j: Journal,
    q: ReadRequest,
    rule: ReadingPolicy,
    edition: Edition,
    a: Access,
    now: int,
    authority: Authority,
) -> ReadGrant | None:
    c = j.commission
    if (
        q.commission != c.fingerprint()
        or a.commission != c.identity
        or a.owner != c.owner
        or a.expires <= now
        or edition.version in a.denied_sources
        or not authority.permits(q.use, q.path, q.method)
    ):
        return None
    request = q.fingerprint()
    return next(
        (
            g
            for g in a.reads
            if g.request == request
            and g.expires > now
            and g.purpose == c.purpose
            and g.beneficiary == c.beneficiary
            and g.version == edition.version
            and set(rule.formats) <= set(g.formats)
            and set(edition.locations) <= set(g.locations)
        ),
        None,
    )


def resolve(
    j: Journal,
    method: Method,
    q: ReadRequest,
    facts: CatalogReply,
    receipt: str,
    a: Access,
    now: int,
) -> Reading:
    ports = method.inputs if q.direction == "input" else method.outputs
    port = next((p for p in ports if p.key == q.port), None)
    if not port or not j.active or now < 0:
        raise Unavailable("unknown_read_slot")
    if q.column:
        if not any(c.key == q.column for c in port.columns):
            raise Unavailable("unknown_read_slot")
        port = port.field(q.column)
    policy = port.meaning.reading
    if not policy or (port.batch and not q.object_id):
        raise Unavailable("missing_read_requirement")
    if any(
        r.request.scope == q.scope
        and r.request.period == q.period
        and r.request.object_id == q.object_id
        and r.policy.kind == policy.kind
        for r in j.readings
    ):
        raise Unavailable("original_selection_pinned")
    selected = select(q, facts, policy, now)
    grant = _grant(j, q, policy, selected, a, now, Authority(j, a, now))
    if not grant:
        raise Unavailable("read_not_granted")
    return Reading(
        receipt=receipt,
        request=q,
        policy=policy,
        edition=selected,
        selected_at=now,
        checked=facts.checked,
        covered_through=facts.covered_through,
        authority=grant.receipt,
        catalog=facts.fingerprint(),
        evidence=facts.evidence,
        delivery=facts.delivery if q.cycle else None,
    )


class Readings:
    def __init__(
        self, j: Journal, a: Access, now: int, authority: Authority | None = None
    ):
        authority = authority or Authority(j, a, now)
        self.denied = set(a.denied_sources)
        self.available = {}
        self.authority = {}
        for r in j.readings:
            if r.selected_at > now:
                continue
            if grant := _grant(j, r.request, r.policy, r.edition, a, now, authority):
                self.available[r.receipt] = r
                self.authority[r.receipt] = grant.receipt

    def uses(self, inv: Invocation) -> tuple[ReadUse, ...]:
        result = []
        for arg in inv.arguments:
            for row in arg.value.rows:
                refs: list[tuple[str | None, Evidence]] = [
                    (None, e) for e in row.evidence
                ]
                refs.extend((c.column, e) for c in row.cells for e in c.evidence)
                for column, e in refs:
                    if e.reading:
                        selected = self.available[e.reading]
                        result.append(
                            ReadUse(
                                port=arg.value.key,
                                object_id=row.identity or selected.request.object_id,
                                column=column,
                                reading=e.reading,
                                grant=self.authority[e.reading],
                                location=e.location,
                                version=e.source,
                                formats=selected.policy.formats,
                            )
                        )
        return tuple(result)

    def eligible(
        self,
        ref: Evidence,
        object_id: str | None = None,
        need: ReadingPolicy | None = None,
    ) -> bool:
        if ref.source in self.denied:
            return False
        if not ref.reading:
            return need is None or ref.kind != need.kind
        selected = self.available.get(ref.reading)
        if (
            not selected
            or ref.source != selected.edition.version
            or selected.policy.kind != ref.kind
            or ref.location not in selected.edition.locations
            or (object_id and selected.request.object_id != object_id)
        ):
            return False
        if need and ref.kind == need.kind:
            return selected.request.mode in need.modes and selected.policy.supports(
                need
            )
        return True

    def visible(self, v: Value, port: Port, member: str | None = None) -> bool:
        if v.coverage and not self.eligible(v.coverage):
            return False
        columns = {c.key: c.meaning.reading for c in port.columns}
        for row in v.rows:
            k = row.identity or member
            if any(not self.eligible(e, k, port.meaning.reading) for e in row.evidence):
                return False
            for cell in row.cells:
                if any(
                    not self.eligible(
                        e, k, columns.get(cell.column) if cell.column else None
                    )
                    for e in cell.evidence
                ):
                    return False
        return True
