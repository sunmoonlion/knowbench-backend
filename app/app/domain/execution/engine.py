"""Pure command transitions. The host owns authentication, CAS and the outbox.

One transition consumes one trusted application decision. Only dispatch returns a
new outbox intent. Commit the new journal and intent atomically with the expected
revision. A compare-and-swap loser must discard both and reload before proceeding.
"""

from app.domain.method_contract.review import review
from app.domain.method_contract.values import verify_value
from app.domain.method_contract.wire import decode

from .admission import Confirmed, Refused, Registered, admit
from .changes import RECOMPUTE, preview
from .editions import CatalogReply, ReadRequest, Unavailable
from .extraction import InvalidExtraction, verify_candidate
from .readings import Readings, resolve
from .records import (
    Access,
    Amendment,
    Approval,
    Candidate,
    Commission,
    Control,
    Correction,
    Delivery,
    Dispatch,
    Impact,
    Input,
    Journal,
    Product,
    Receipt,
    Retry,
    Settlement,
    Signoff,
    Submission,
    Verdict,
)
from .reuse import verified
from .rights import Authority
from .runtime import Frontier, Run
from .settlement import check_settlement


def _duplicate[T](stored: tuple[T, ...], new: T, key: str = "receipt") -> bool:
    for existing in stored:
        if getattr(existing, key) == getattr(new, key):
            if existing != new:
                raise Refused("conflicting_receipt")
            return True
    return False


class Engine:
    def __init__(self, wire: bytes, *, authority: Registered | Confirmed):
        definition, self.pin, self.order = admit(wire, authority)
        self.bindings = (
            dict(authority.preparation.inputs)
            if isinstance(authority, Confirmed)
            else {}
        )
        self.demand = review(definition)
        self.methods = {m.version: m for m in definition.methods}
        self.root = self.methods[definition.root]

    def start(self, c: Commission) -> Journal:
        if (
            (self.order is not None and c != self.order)
            or (self.order is None and (c.entitlement.kind == "instant" or c.terms))
            or c.entitlement.kind == "included"
            or c.definition != self.pin
            or c.version != self.root.version
            or c.purpose != self.root.purpose
            or c.currency != self.root.limits.currency
        ):
            raise Refused("commission_mismatch")
        return Journal(commission=c)

    def restore(
        self, data: bytes, *, expected_digest: str, commission: Commission
    ) -> Journal:
        """Restore a server-owned journal at the last committed revision."""
        self.start(commission)
        j = decode(Journal, data, maximum=32_000_000)
        if j.commission != commission or j.fingerprint() != expected_digest:
            raise Refused("stale_snapshot")
        return j

    def _check(self, j: Journal, expected: int) -> None:
        if j.revision != expected:
            raise Refused("stale_revision")
        self.start(j.commission)

    def inspect(self, j: Journal, a: Access, now: int) -> Frontier:
        self._check(j, j.revision)
        if (
            now < 0
            or j.commission.owner != a.owner
            or j.commission.identity != a.commission
        ):
            raise Refused("wrong_commission")
        return Run(self.methods, j, a, now).evaluate()

    def pin_reading(
        self,
        j: Journal,
        request: ReadRequest,
        facts: CatalogReply,
        receipt: str,
        a: Access,
        now: int,
        *,
        expected: int,
    ) -> Journal:
        """Record a trusted source check once. Never fetch, subscribe or purchase."""
        self._check(j, expected)
        method = self.methods.get(request.method)
        if (
            not method
            or a.owner != j.commission.owner
            or a.commission != j.commission.identity
        ):
            raise Refused("wrong_read_request")
        for previous in j.readings:
            if previous.receipt == receipt:
                if (
                    previous.request == request
                    and previous.catalog == facts.fingerprint()
                ):
                    return j
                raise Refused("conflicting_receipt")
        if j.commission.stale_facts(now):
            raise Refused("fact_expired")
        try:
            selected = resolve(j, method, request, facts, receipt, a, now)
        except Unavailable as exc:
            raise Refused(str(exc)) from exc
        return j.model_copy(
            update={"revision": expected + 1, "readings": (*j.readings, selected)}
        )

    def supply(
        self, j: Journal, value: Input, a: Access, now: int, *, expected: int
    ) -> Journal:
        self._check(j, expected)
        if _duplicate(j.input_history, value):
            return j
        if j.commission.stale_facts(now):
            raise Refused("fact_expired")
        if self.order and self.bindings.get(value.value.key) != value.fingerprint():
            raise Refused("changed_prepared_inputs")
        port = next((p for p in self.root.inputs if p.key == value.value.key), None)
        if (
            not port
            or not j.active
            or now >= a.expires
            or now < 0
            or j.commission.owner != a.owner
            or j.commission.identity != a.commission
            or not Readings(j, a, now).visible(value.value, port)
            or port.key not in a.allowed_inputs
            or any(item.value.key == port.key for item in j.inputs)
        ):
            raise Refused("unavailable_input")
        verify_value(port, value.value, origin=True)
        return j.model_copy(
            update={"revision": expected + 1, "inputs": (*j.inputs, value)}
        )

    def preview(
        self, j: Journal, replacements: tuple[Input, ...], a: Access, now: int
    ) -> Impact:
        """Inspect one authorized replacement against this exact saved snapshot."""
        self._check(j, j.revision)
        if self.order and any(
            self.bindings.get(r.value.key) != r.fingerprint() for r in replacements
        ):
            raise Refused("requires_new_confirmation")
        run = Run(self.methods, j, a, now)
        view = run.evaluate()
        if (
            not j.active
            or not a.may_amend
            or now < 0
            or view.waiting.get("root")
            in {
                "access",
                "method_access",
                "collection_pending",
                "reservation_pending",
                "use_changed",
            }
            or "charge_discrepancy" in view.waiting.values()
        ):
            raise Refused("amendment_forbidden")
        ports = {p.key: p for p in self.root.inputs}
        previous = {i.value.key: i for i in j.input_history}
        known = {i.receipt for i in j.input_history}
        seen: set[str] = set()
        reads = Readings(j, a, now)
        for item in replacements:
            key = item.value.key
            if (
                key not in previous
                or key in seen
                or item.receipt in known
                or key not in a.allowed_inputs
                or not reads.visible(item.value, ports[key])
                or not reads.visible(previous[key].value, ports[key])
                or previous[key].value == item.value
            ):
                raise Refused("invalid_replacement")
            verify_value(ports[key], item.value, origin=True)
            seen.add(key)
            known.add(item.receipt)
        if not seen:
            raise Refused("empty_amendment")
        prospective = Run(self.methods, j, a, now, additions=replacements)
        prospective.evaluate()
        return preview(run, prospective, replacements)

    def amend(
        self, j: Journal, item: Amendment, a: Access, now: int, *, expected: int
    ) -> Journal:
        """Record a confirmed input revision. No send, approval, charge or new signoff."""
        self._check(j, expected)
        if _duplicate(j.amendments, item):
            return j
        if (
            item.authorization != a.authorization
            or self.preview(j, item.replacements, a, now) != item.preview
        ):
            raise Refused("stale_preview")
        if item.preview.unresolved:
            raise Refused("reconcile_original")
        return j.model_copy(
            update={"revision": expected + 1, "amendments": (*j.amendments, item)}
        )

    def approve(
        self, j: Journal, item: Approval, a: Access, now: int, *, expected: int
    ) -> Journal:
        self._check(j, expected)
        if _duplicate(j.approvals, item):
            return j
        action = self.inspect(j, a, now).approval.get(item.action)
        if (
            not action
            or item.rule not in action.approvals
            or (action.amendment and item.rule == RECOMPUTE and not a.may_amend)
            or item.authorization != a.authorization
            or item.expires <= now
        ):
            raise Refused("wrong_approval")
        return j.model_copy(
            update={"revision": expected + 1, "approvals": (*j.approvals, item)}
        )

    def dispatch(
        self, j: Journal, action: str, a: Access, now: int, *, expected: int
    ) -> tuple[Journal, Dispatch | None]:
        self._check(j, expected)
        if any(d.invocation.fingerprint() == action for d in j.dispatches):
            return j, None
        inv = self.inspect(j, a, now).ready.get(action)
        if not inv:
            raise Refused("not_ready")
        ids = tuple(
            p.receipt
            for p in j.approvals
            if p.action == action
            and p.authorization == a.authorization
            and p.expires > now
        )
        authority = Authority(j, a, now)
        intent = Dispatch(
            invocation=inv,
            capacity_revision=a.capacity.revision,
            recomputable=inv.implementation in a.recomputable,
            reads=Readings(j, a, now).uses(inv),
            methods=tuple(authority.by_id[i] for i in inv.chain),
            authorization=a.authorization,
            approvals=ids,
            at=now,
        )
        return j.model_copy(
            update={"revision": expected + 1, "dispatches": (*j.dispatches, intent)}
        ), intent

    def record(self, j: Journal, r: Receipt, *, expected: int) -> Journal:
        """Record verified effects even after pause, stop, expiry or revocation."""
        self._check(j, expected)
        if _duplicate(j.receipts, r):
            return j
        inv = next(
            (
                d.invocation
                for d in j.dispatches
                if d.invocation.fingerprint() == r.action
            ),
            None,
        )
        if inv is None or (r.path, r.attempt, r.implementation) != (
            inv.path,
            inv.attempt,
            inv.implementation,
        ):
            raise Refused("foreign_result")
        if inv.currency != r.currency:
            raise Refused("charge_currency")
        old = next(
            (item for item in reversed(j.receipts) if item.action == r.action), None
        )
        if old and old.outcome != "unknown":
            if (
                old.outcome != r.outcome
                or old.artifact != r.artifact
                or old.inventory != r.inventory
                or (old.charge is not None and old.charge != r.charge)
            ):
                raise Refused("conflicting_effect")
            if old.charge == r.charge:
                return j
        return j.model_copy(
            update={"revision": expected + 1, "receipts": (*j.receipts, r)}
        )

    def settle(self, j: Journal, item: Settlement, *, expected: int) -> Journal:
        """Reconcile the original use. This transition never triggers payment."""
        self._check(j, expected)
        if _duplicate(j.settlements, item) or _duplicate(j.settlements, item, "site"):
            return j
        check_settlement(j, item)
        return j.model_copy(
            update={"revision": expected + 1, "settlements": (*j.settlements, item)}
        )

    def submit(
        self,
        j: Journal,
        action: str,
        receipt: str,
        artifact: str,
        payload: bytes,
        *,
        expected: int,
        correction: Correction | None = None,
        access: Access | None = None,
        now: int | None = None,
    ) -> Journal:
        """Store a candidate from an authenticated extraction tied to this artifact."""
        self._check(j, expected)
        value = decode(Candidate, payload)
        item = Submission(
            action=action,
            receipt=receipt,
            artifact=artifact,
            candidate=value,
            correction=correction,
        )
        if _duplicate(j.submissions, item):
            return j
        fact = next(
            (
                r
                for r in j.receipts
                if r.action == action
                and r.artifact == artifact
                and r.outcome == "successful"
            ),
            None,
        )
        if not j.active or not fact:
            raise Refused("missing_receipt")
        inv = next(
            d.invocation for d in j.dispatches if d.invocation.fingerprint() == action
        )
        prior = [s for s in j.submissions if s.action == action]
        if prior or correction:
            if (
                not correction
                or len(prior) != 1
                or prior[0].fingerprint() != correction.previous
                or not self.methods[inv.method].correct_once
                or access is None
                or now is None
                or access.authorization != correction.authorization
                or any(
                    s.correction and s.correction.receipt == correction.receipt
                    for s in j.submissions
                )
                or any(
                    p.verdict.permitted and correction.previous in p.examination.origins
                    for p in j.products
                )
            ):
                raise Refused("correction_forbidden")
            view = self.inspect(j, access, now)
            if not any(
                view.waiting.get(f"{inv.path}:{port.key}")
                in ("missing_result", "unusable_verdict")
                for port in self.methods[inv.method].outputs
            ):
                raise Refused("correction_not_needed")
        try:
            verify_candidate(self.methods[inv.method], fact, value)
        except InvalidExtraction as exc:
            raise Refused(str(exc)) from exc
        return j.model_copy(
            update={"revision": expected + 1, "submissions": (*j.submissions, item)}
        )

    def assess(
        self, j: Journal, item: Verdict, a: Access, now: int, *, expected: int
    ) -> Journal:
        """Apply the rule authority's result, never a model-supplied status flag."""
        self._check(j, expected)
        if _duplicate(tuple(p.verdict for p in j.products), item):
            return j
        target = self.inspect(j, a, now).checks.get(item.examination)
        if not target or target.rule != item.rule or item.expires <= now:
            raise Refused("wrong_examination")
        product = Product(examination=target, verdict=item)
        if item.carry and (
            not j.amendments
            or not self.methods[target.method].reusable
            or not verified(j, product, a, now)
        ):
            raise Refused("invalid_reuse")
        return j.model_copy(
            update={"revision": expected + 1, "products": (*j.products, product)}
        )

    def retry(self, j: Journal, r: Retry, *, expected: int) -> Journal:
        """Only a new explicit instruction after a confirmed no-effect failure."""
        self._check(j, expected)
        if _duplicate(j.retries, r) or _duplicate(j.retries, r, "action"):
            return j
        last = next((t for t in reversed(j.receipts) if t.action == r.action), None)
        previous = next(
            (
                d.invocation
                for d in j.dispatches
                if d.invocation.fingerprint() == r.action
            ),
            None,
        )
        if (
            not j.active
            or not previous
            or not last
            or last.outcome != "no_effect"
            or last.charge != 0
            or last.attempt >= self.methods[previous.method].max_attempts
        ):
            raise Refused("retry_forbidden")
        return j.model_copy(
            update={"revision": expected + 1, "retries": (*j.retries, r)}
        )

    def control(self, j: Journal, item: Control, *, expected: int) -> Journal:
        self._check(j, expected)
        if _duplicate(j.controls, item):
            return j
        if (j.controls and j.controls[-1].action == "stop") or (
            item.action != "stop" and (item.action == "resume") == j.active
        ):
            raise Refused("invalid_control")
        return j.model_copy(
            update={"revision": expected + 1, "controls": (*j.controls, item)}
        )

    def sign(
        self, j: Journal, item: Signoff, a: Access, now: int, *, expected: int
    ) -> Journal:
        self._check(j, expected)
        view = self.inspect(j, a, now)
        target = item.target
        product = (
            view.deliverable.get(target.output)
            if target.object_id is None
            else view.members.get((target.output, target.object_id))
        )
        if not product or target != Delivery.of(product):
            raise Refused("not_deliverable")
        if _duplicate(j.signoffs, item) or any(s.target == target for s in j.signoffs):
            return j
        return j.model_copy(
            update={"revision": expected + 1, "signoffs": (*j.signoffs, item)}
        )
