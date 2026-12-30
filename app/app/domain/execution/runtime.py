"""Rebuild the ready frontier from an admitted definition and accepted facts only."""

from collections import Counter
from dataclasses import dataclass, field

from app.domain.method_contract.capacity import resources
from app.domain.method_contract.model import Call, Method, Port, Version
from app.domain.method_contract.values import Value, verify_value

from .flow import GuardCheck, Values, Wait, bind, check_guard, collect, one
from .output import ReturnRequest
from .purpose import still_needed
from .records import Access, Argument, Examination, Invocation, Journal, Product


@dataclass
class Frontier:
    """Internal view for the application. Never send raw arguments to a browser."""

    ready: dict[str, Invocation] = field(default_factory=dict)
    approval: dict[str, Invocation] = field(default_factory=dict)
    requests: dict[str, ReturnRequest] = field(default_factory=dict)
    checks: dict[str, Examination] = field(default_factory=dict)
    deliverable: dict[str, Product] = field(default_factory=dict)
    waiting: dict[str, str] = field(default_factory=dict)
    decisions: dict[str, GuardCheck] = field(default_factory=dict)
    outstanding: tuple[str, ...] = ()
    unsettled: tuple[str, ...] = ()
    paid: int = 0
    reserved: int = 0
    complete: bool = False
    signed: bool = False


def visible(v: Value, access: Access) -> bool:
    refs = [e for row in v.rows for e in row.evidence]
    refs.extend(e for row in v.rows for c in row.cells for e in c.evidence)
    if v.coverage:
        refs.append(v.coverage)
    return not any(e.source in access.denied_sources for e in refs)


@dataclass(frozen=True)
class Frame:
    path: str
    method: Method
    inputs: dict[str, Argument]
    approvals: tuple[str, ...]
    causes: tuple[str, ...]
    enclosing_batch: int = 0


class Run:
    def __init__(
        self, methods: dict[Version, Method], journal: Journal, access: Access, now: int
    ):
        self.methods = methods
        self.log = journal
        self.auth = access
        self.now = now
        self.commission = journal.commission
        self.token = self.commission.fingerprint()
        self.limit = min(
            self.commission.limit,
            methods[self.commission.version].limits.cost,
            access.capacity.cost,
        )
        self.loads = Counter(
            r for d in journal.dispatches for r in resources(d.invocation.required)
        )
        self.sent = {d.invocation.path: d.invocation for d in journal.dispatches}
        self.receipts = {r.action: r for r in journal.receipts}
        self.produced = {c.action: c for c in journal.submissions}
        self.assessed = {p.examination.fingerprint(): p for p in journal.products}
        self.terminal: set[str] = set()
        self.accepted: dict[str, Product] = {}
        actions = [d.invocation.fingerprint() for d in journal.dispatches]
        paid, held = journal.charges()
        self.out = Frontier(
            paid=paid,
            reserved=held,
            outstanding=tuple(
                k
                for k in actions
                if k not in self.receipts or self.receipts[k].outcome == "unknown"
            ),
            unsettled=tuple(
                k
                for k in actions
                if k in self.receipts and self.receipts[k].charge is None
            ),
        )

    def evaluate(self) -> Frontier:
        a = self.auth
        if (
            a.owner != self.commission.owner
            or a.commission != self.commission.identity
            or a.expires <= self.now
        ):
            self.out.waiting["root"] = "access"
            return self.out
        if not self.log.active:
            self.out.waiting["root"] = self.log.controls[-1].action
            return self.out
        # Preserve actual liabilities, even when an upstream bill exceeds the
        # reservation. The host must reconcile before further effects or delivery.
        for dispatch in self.log.dispatches:
            inv = dispatch.invocation
            receipt = self.receipts.get(inv.fingerprint())
            if receipt and receipt.charge is not None and receipt.charge > inv.reserve:
                self.out.waiting[inv.path] = "charge_discrepancy"
                return self.out
        method = self.methods[self.commission.version]
        inputs = {}
        for supplied in self.log.inputs:
            key = supplied.value.key
            if key in a.allowed_inputs and visible(supplied.value, a):
                inputs[key] = Argument(
                    value=supplied.value,
                    origins=(supplied.fingerprint(),),
                    uses=("bind", "branch"),
                )
        for port in method.inputs:
            if port.key not in inputs:
                self.out.waiting[f"root:{port.key}"] = "input_or_access"
        values = self.visit(Frame("root", method, inputs, (), ()))
        self.check_frontier()
        done = len(values) == len(method.outputs) and not self.out.waiting
        for check in method.checks:
            arg = values.get(check.output)
            if not arg or not (done or check.independent):
                continue
            if check.output in a.allowed_outputs and "deliver" in arg.uses:
                self.out.deliverable[check.output] = self.accepted[arg.origins[0]]
            else:
                self.out.waiting[f"root:{check.output}"] = "delivery_right"
        self.out.complete = (
            done
            and len(self.out.deliverable) == len(method.outputs)
            and not self.out.outstanding
            and not self.out.unsettled
        )
        signed = {s.product for s in self.log.signoffs}
        self.out.signed = self.out.complete and all(
            p.fingerprint() in signed for p in self.out.deliverable.values()
        )
        return self.out

    def visit(self, f: Frame) -> dict[str, Argument]:
        if (
            f.path in self.auth.denied_paths
            or f.method.version not in self.auth.versions
        ):
            self.out.waiting[f.path] = "method_access"
            return {}
        if f.method.tool:
            if len(f.inputs) != len(f.method.inputs):
                self.out.waiting[f.path] = "input"
                return {}
            return self.leaf(f)
        return self.expert(f)

    def examine(
        self, f: Frame, p: Port, value: Value, refs: tuple[str, ...]
    ) -> Argument | None:
        at = f"{f.path}:{p.key}"
        try:
            verify_value(p, value)
        except ValueError:
            self.out.waiting[at] = "invalid_result"
            return None
        if not visible(value, self.auth):
            self.out.waiting[at] = "source_revoked"
            return None
        rule = next(c.rule for c in f.method.checks if c.output == p.key)
        check = Examination(
            commission=self.token,
            path=f.path,
            method=f.method.version,
            rule=rule,
            value=value,
            origins=refs,
        )
        key = check.fingerprint()
        product = self.assessed.get(key)
        if product is None:
            self.out.waiting[at] = "needs_verification"
            self.out.checks[key] = check
            return None
        proof = product.fingerprint()
        verdict = product.verdict
        if (
            verdict.expires <= self.now
            or not verdict.permitted
            or proof in self.auth.revoked_products
        ):
            self.out.waiting[at] = "unusable_verdict"
            return None
        self.accepted[proof] = product
        return Argument(value=value, origins=(proof,), uses=verdict.permitted)

    def capacity_shortage(self, f: Frame) -> str | None:
        # Count prior attempts including unknown effects. A changed envelope
        # restricts new sends only. The journal still accepts the original bill.
        capacity = self.auth.capacity
        if capacity.currency != self.commission.currency:
            return "currency"
        largest = max(
            [f.enclosing_batch]
            + [len(f.inputs[p.key].value.rows) for p in f.method.inputs if p.batch]
        )
        if largest > capacity.max_batch:
            return "batch_capacity"
        return None

    def check_frontier(self) -> None:
        """Avoid starting an arbitrary prefix when simultaneous work exceeds a limit."""
        active = (*self.out.ready.values(), *self.out.approval.values())
        if not active:
            return
        capacity = self.auth.capacity
        extra = sum(inv.reserve for inv in active)
        need = Counter(r for inv in active for r in resources(inv.required))
        short = set(
            capacity.exceeded(Counter({r: self.loads[r] + n for r, n in need.items()}))
        )
        common = None
        if len(self.log.dispatches) + len(active) > capacity.attempts:
            common = "attempts_capacity"
        elif self.out.paid + self.out.reserved + extra > self.limit:
            common = "budget"
        for upcoming in (self.out.ready, self.out.approval):
            for key, inv in tuple(upcoming.items()):
                if common or not short.isdisjoint(resources(inv.required)):
                    self.out.waiting[inv.path] = common or "resource_capacity"
                    del upcoming[key]

    def leaf(self, f: Frame) -> dict[str, Argument]:
        m = f.method
        assert m.tool
        sent = self.sent.get(f.path)
        retry = sent and any(r.action == sent.fingerprint() for r in self.log.retries)
        attempt = (sent.attempt if sent else 0) + (1 if retry or not sent else 0)
        original_rules = sent.approvals if sent and not retry else ()
        approval_rules = (
            original_rules
            if sent and not retry
            else tuple(
                dict.fromkeys((*f.approvals, *m.approvals, *self.auth.extra_approvals))
            )
        )
        inv = Invocation(
            commission=self.token,
            path=f.path,
            method=m.version,
            implementation=m.tool,
            attempt=attempt,
            arguments=tuple(f.inputs[p.key] for p in m.inputs),
            dependencies=f.causes,
            required=m.rights,
            approvals=approval_rules,
            reserve=m.reserve,
            currency=m.limits.currency,
        )
        action = inv.fingerprint()
        if sent and not retry and sent != inv:
            self.out.waiting[f.path] = "changed_request"
            return {}
        if any(
            not any(grant.covers(r) for grant in self.auth.rights) for r in m.rights
        ):
            self.out.waiting[f.path] = "resource_access"
            return {}
        if not sent or retry:
            valid = {
                a.rule
                for a in self.log.approvals
                if a.action == action
                and a.authorization == self.auth.authorization
                and a.expires > self.now
            }
            if shortage := self.capacity_shortage(f):
                self.out.waiting[f.path] = shortage
            elif not set(inv.approvals) <= valid:
                self.out.approval[action] = inv
                self.out.waiting[f.path] = "approval"
            else:
                self.out.ready[action] = inv
                self.out.waiting[f.path] = "ready"
            return {}
        receipt = self.receipts.get(action)
        if receipt and (
            receipt.outcome == "failed"
            or (receipt.outcome == "no_effect" and sent.attempt >= m.max_attempts)
        ):
            self.terminal.add(f.path)
        if not receipt or receipt.outcome != "successful":
            self.out.waiting[f.path] = receipt.outcome if receipt else "await_receipt"
            return {}
        if any(
            c.evidence.source in self.auth.denied_sources for c in receipt.inventory
        ):
            self.out.waiting[f.path] = "source_revoked"
            return {}
        item = self.produced.get(action)
        if not item:
            assert receipt.artifact
            self.out.requests[action] = ReturnRequest(
                action=action,
                artifact=receipt.artifact,
                method=m.version,
                fields=m.outputs,
            )
            self.out.waiting[f.path] = "candidate"
            return {}
        outputs = {v.key: v for v in item.candidate.values}
        results: dict[str, Argument] = {}
        for p in m.outputs:
            if p.key not in outputs:
                self.out.waiting[f"{f.path}:{p.key}"] = "missing_result"
            elif arg := self.examine(
                f, p, outputs[p.key], (action, item.fingerprint())
            ):
                results[p.key] = arg
        return self.releasable(m, results)

    @staticmethod
    def releasable(m: Method, values: dict[str, Argument]) -> dict[str, Argument]:
        if len(values) == len(m.outputs):
            return values
        return {
            c.output: values[c.output]
            for c in m.checks
            if c.independent and c.output in values
        }

    def child(
        self, f: Frame, c: Call, available: Values, done: dict[str, tuple[str, ...]]
    ) -> dict[str, Argument] | None:
        path = f"{f.path}/{c.key}"
        causes = list(f.causes)
        if c.when:
            check = check_guard(available, c.when)
            self.out.decisions[path] = check
            if not check.selected():
                return None
            causes.extend(check.origins)
        for dep in c.after:
            if dep not in done:
                raise Wait("after")
            causes.extend(done[dep])
        child = self.methods[c.method]
        ports = {p.key: p for p in child.inputs}
        args = {
            b.target: bind(
                available, b, ports[b.target], "bind", each=b.target == c.each
            )
            for b in c.inputs
        }
        approvals = tuple(dict.fromkeys((*f.approvals, *f.method.approvals)))
        if c.each is None:
            return self.visit(
                Frame(path, child, args, approvals, tuple(causes), f.enclosing_batch)
            )
        column = args[c.each]
        items: dict[str, list[tuple[str, Argument]]] = {
            p.key: [] for p in child.outputs
        }
        for row in column.value.rows:
            if not row.identity:
                raise Wait("missing_identity")
            element = one(column, row, ports[c.each])
            result = self.visit(
                Frame(
                    f"{path}[{row.identity}]",
                    child,
                    {**args, c.each: element},
                    approvals,
                    tuple(causes),
                    max(f.enclosing_batch, len(column.value.rows)),
                )
            )
            if f"{path}[{row.identity}]" in self.terminal:
                self.terminal.add(path)
            for name, arg in result.items():
                items[name].append((row.identity, arg))
        return {
            k: collect(k, column, group)
            for k, group in items.items()
            if len(group) == len(column.value.rows)
        }

    def withdraw_unused(self, f: Frame, available: Values) -> None:
        prefix = f.path + "/"
        failed = {c.key for c in f.method.calls if prefix + c.key in self.terminal}
        if not failed:
            return
        keep = still_needed(f.method, available, failed)
        if not keep:
            self.terminal.add(f.path)
        for upcoming in (self.out.ready, self.out.approval):
            for key, action in tuple(upcoming.items()):
                if not action.path.startswith(prefix):
                    continue
                first = action.path[len(prefix) :].split("/", 1)[0].split("[", 1)[0]
                if first not in keep:
                    del upcoming[key]
                    self.out.waiting[action.path] = "no_remaining_use"

    def expert(self, f: Frame) -> dict[str, Argument]:
        available: Values = {(None, k): v for k, v in f.inputs.items()}
        done: dict[str, tuple[str, ...]] = {}
        pending = list(f.method.calls)
        while pending:
            later: list[Call] = []
            blocked: dict[str, str] = {}
            for c in pending:
                path = f"{f.path}/{c.key}"
                try:
                    child = self.child(f, c, available, done)
                except Wait as issue:
                    blocked[path] = issue.why
                    later.append(c)
                    continue
                if child is not None:
                    available.update({(c.key, k): v for k, v in child.items()})
                    if len(child) == len(self.methods[c.method].outputs):
                        done[c.key] = tuple(
                            x for v in child.values() for x in v.origins
                        )
            if len(later) == len(pending):
                self.out.waiting.update(blocked)
                break
            pending = later
        self.withdraw_unused(f, available)
        values: dict[str, Argument] = {}
        ports = {p.key: p for p in f.method.outputs}
        for b in f.method.exports:
            p = ports[b.target]
            try:
                received = bind(available, b, p, "return")
            except Wait as exc:
                self.out.waiting[f"{f.path}:{p.key}"] = exc.why
                continue
            if approved := self.examine(f, p, received.value, received.origins):
                values[p.key] = approved
        return self.releasable(f.method, values)
