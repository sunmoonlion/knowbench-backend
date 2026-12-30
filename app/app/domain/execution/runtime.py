"""Rebuild the ready frontier from an admitted definition and accepted facts only."""

from collections import Counter
from dataclasses import dataclass, field, replace

from app.domain.method_contract.capacity import resources
from app.domain.method_contract.model import Call, Method, Port, Version
from app.domain.method_contract.values import Value, verify_value

from .delivery import Exclusion, Series, SeriesMap, exported_members, review_outputs
from .flow import GuardCheck, Values, Wait, bind, check_guard, collect, one
from .intents import intent
from .output import ReturnRequest
from .provenance import read_inputs
from .purpose import still_needed
from .readings import Readings
from .records import Access, Argument, Examination, Input, Invocation, Journal, Product
from .rights import Authority


@dataclass
class Frontier:
    """Internal view for the application. Never send raw arguments to a browser."""

    ready: dict[str, Invocation] = field(default_factory=dict)
    approval: dict[str, Invocation] = field(default_factory=dict)
    requests: dict[str, ReturnRequest] = field(default_factory=dict)
    checks: dict[str, Examination] = field(default_factory=dict)
    deliverable: dict[str, Product] = field(default_factory=dict)
    members: dict[tuple[str, str], Product] = field(default_factory=dict)
    exclusions: dict[str, Exclusion] = field(default_factory=dict)
    signed_members: set[tuple[str, str]] = field(default_factory=set)
    reused: dict[str, tuple[str, ...]] = field(default_factory=dict)
    waiting: dict[str, str] = field(default_factory=dict)
    decisions: dict[str, GuardCheck] = field(default_factory=dict)
    outstanding: tuple[str, ...] = ()
    unsettled: tuple[str, ...] = ()
    pending_uses: tuple[str, ...] = ()
    paid: int = 0
    reserved: int = 0
    complete: bool = False
    signed: bool = False


@dataclass(frozen=True)
class Frame:
    path: str
    method: Method
    inputs: dict[str, Argument]
    approvals: tuple[str, ...]
    causes: tuple[str, ...]
    enclosing_batch: int = 0
    member: str | None = None
    site: tuple[str, ...] = ()
    chain: tuple[str, ...] = ()


class Run:
    def __init__(
        self,
        methods: dict[Version, Method],
        journal: Journal,
        access: Access,
        now: int,
        *,
        additions: tuple[Input, ...] = (),
    ):
        self.methods = methods
        self.log = journal
        self.authority = Authority(journal, access, now)
        self.reads = Readings(journal, access, now, self.authority)
        self.inputs = (*journal.input_history, *additions)
        self.planned: dict[str, Invocation] = {}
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
        self.issued = {d.invocation.path: d for d in journal.dispatches}
        self.sent = {p: d.invocation for p, d in self.issued.items()}
        self.change = (
            journal.amendments[-1].fingerprint() if journal.amendments else None
        )
        self.observed: set[str] = set()
        self.history = (
            {p.fingerprint(): p for p in journal.products} if journal.amendments else {}
        )
        self.receipts = {r.action: r for r in journal.receipts}
        self.produced = {c.action: c for c in journal.submissions}
        self.assessed = {p.examination.fingerprint(): p for p in journal.products}
        self.terminal: set[str] = set()
        self.accepted: dict[str, Product] = {}
        self.series: SeriesMap = {}
        actions = [d.invocation.fingerprint() for d in journal.dispatches]
        paid, held = journal.charges()
        self.activated = journal.activated()
        closed = {s.site for s in journal.settlements}
        self.out = Frontier(
            pending_uses=tuple(k for k in self.activated if k not in closed),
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
        if self.commission.stale_facts(self.now):
            self.out.waiting["root"] = "fact_expired"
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
        ports = {p.key: p for p in method.inputs}
        inputs = {
            key: arg
            for key, arg in read_inputs(self.inputs).items()
            if key in a.allowed_inputs and self.reads.visible(arg.value, ports[key])
        }
        for port in method.inputs:
            if port.key not in inputs:
                self.out.waiting[f"root:{port.key}"] = "input_or_access"
        if self.commission.terms and len(inputs) != len(ports):
            return self.out
        values = self.visit(Frame("root", method, inputs, (), ()))
        self.check_frontier()
        for path in self.out.exclusions:
            if self.out.waiting.get(path) in ("no_effect", "failed"):
                del self.out.waiting[path]
        done = len(values) == len(method.outputs) and not self.out.waiting
        for check in method.checks:
            if check.output in a.allowed_outputs:
                series = self.series.get(("root", check.output))
                if series:
                    for identity, member in series.items.items():
                        if (
                            "deliver" in member.uses
                            and (check.output, identity) not in a.withheld_items
                        ):
                            self.out.members[check.output, identity] = self.accepted[
                                member.origins[0]
                            ]
            arg = values.get(check.output)
            if not arg or not (done or check.independent):
                continue
            withheld = any(
                (check.output, row.identity) in a.withheld_items
                for row in arg.value.rows
                if row.identity
            )
            if (
                check.output in a.allowed_outputs
                and "deliver" in arg.uses
                and not withheld
            ):
                self.out.deliverable[check.output] = self.accepted[arg.origins[0]]
            else:
                self.out.waiting[f"root:{check.output}"] = "delivery_right"
        self.out.complete = (
            done
            and len(self.out.deliverable) == len(method.outputs)
            and not self.out.outstanding
            and not self.out.unsettled
            and not self.out.pending_uses
        )
        signed = {s.target.product for s in self.log.signoffs}
        self.out.signed_members = {
            k for k, p in self.out.members.items() if p.fingerprint() in signed
        }
        self.out.signed = self.out.complete and all(
            p.fingerprint() in signed for p in self.out.deliverable.values()
        )
        return self.out

    def visit(self, f: Frame) -> dict[str, Argument]:
        grant, error = self.authority.check(
            f.site, f.path, f.method.version, f.chain[-1] if f.chain else None
        )
        if not grant:
            self.out.waiting[f.path] = error or "method_access"
            return {}
        f = replace(f, chain=(*f.chain, grant))
        if any(
            p.key in f.inputs
            and not self.reads.visible(f.inputs[p.key].value, p, f.member)
            for p in f.method.inputs
        ):
            self.out.waiting[f.path] = "knowledge_unavailable"
            return {}
        if f.method.tool:
            if len(f.inputs) != len(f.method.inputs):
                self.out.waiting[f.path] = "input"
                return {}
            return self.leaf(f)
        return self.expert(f)

    def examine(
        self,
        f: Frame,
        p: Port,
        value: Value,
        refs: tuple[str, ...],
        identity: str | None,
    ) -> Argument | None:
        at = f"{f.path}:{p.key}"
        rule = next(c for c in f.method.checks if c.output == p.key)
        criterion = rule.rule
        if identity is not None:
            assert rule.members and p.batch
            at += f"[{identity}]"
            criterion = rule.members.rule
            p = p.model_copy(
                update={
                    "batch": p.batch.model_copy(
                        update={"minimum": 1, "maximum": 1, "required_ids": (identity,)}
                    )
                }
            )
        try:
            verify_value(p, value)
        except ValueError:
            self.out.waiting[at] = "invalid_result"
            return None
        if not self.reads.visible(value, p, f.member):
            self.out.waiting[at] = "source_revoked"
            return None
        check = Examination(
            commission=self.token,
            path=f.path,
            method=f.method.version,
            rule=criterion,
            object_id=identity,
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
        if self.commission.terms:
            sites = {self.authority.by_id[inv.chain[1]].use.site[0] for inv in active}
            extra += sum(
                t.fee
                for t in self.commission.terms
                if t.site in sites and t.site not in self.activated
            )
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
        try:
            inv, upcoming = intent(self, f)
        except Wait as issue:
            self.out.waiting[f.path] = issue.why
            return {}
        action = inv.fingerprint()
        if any(
            not any(grant.covers(r) for grant in self.auth.rights) for r in m.rights
        ):
            self.out.waiting[f.path] = "resource_access"
            return {}
        if upcoming:
            self.planned[inv.path] = inv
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
            or (receipt.outcome == "no_effect" and inv.attempt >= m.max_attempts)
        ):
            self.terminal.add(f.path)
        if not receipt or receipt.outcome != "successful":
            self.out.waiting[f.path] = receipt.outcome if receipt else "await_receipt"
            return {}
        if any(
            not self.reads.eligible(c.evidence, c.row or f.member)
            for c in receipt.inventory
        ):
            self.out.waiting[f.path] = "source_revoked"
            return {}
        self.observed.add(action)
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
        raw = {}
        for p in m.outputs:
            if p.key not in outputs:
                self.out.waiting[f"{f.path}:{p.key}"] = "missing_result"
            else:
                raw[p.key] = Argument(
                    value=outputs[p.key], origins=(action, item.fingerprint()), uses=()
                )
        return self.review_outputs(f, raw, {})

    def review_outputs(
        self, f: Frame, raw: dict[str, Argument], pieces: dict[str, Series]
    ) -> dict[str, Argument]:
        return review_outputs(
            f.method,
            f.path,
            raw,
            pieces,
            assess=lambda p, v, refs, identity: self.examine(f, p, v, refs, identity),
            published=self.series,
            waiting=self.out.waiting,
            exclusions=self.out.exclusions,
        )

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
                Frame(
                    path,
                    child,
                    args,
                    approvals,
                    tuple(causes),
                    f.enclosing_batch,
                    f.member,
                    (*f.site, c.key),
                    f.chain,
                )
            )
        column = args[c.each]
        items: dict[str, list[tuple[str, Argument]]] = {
            p.key: [] for p in child.outputs
        }
        failures: dict[str, Exclusion] = {}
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
                    row.identity,
                    (*f.site, c.key),
                    f.chain,
                )
            )
            member_path = f"{path}[{row.identity}]"
            if member_path in self.terminal:
                self.terminal.add(path)
                dispatch = self.sent.get(member_path)
                fact = self.receipts.get(dispatch.fingerprint()) if dispatch else None
                if fact and fact.outcome in ("failed", "no_effect"):
                    failures[row.identity] = Exclusion(member_path, fact.fingerprint())
            for name, arg in result.items():
                items[name].append((row.identity, arg))
        for key, group in items.items():
            self.series[path, key] = Series.collected(key, column, group, failures)
        return {
            k: collect(k, column, group)
            for k, group in items.items()
            if len(group) == len(column.value.rows)
        }

    def withdraw_unused(
        self, f: Frame, available: Values, pieces: dict[str, Series]
    ) -> None:
        prefix = f.path + "/"
        failed = {c.key for c in f.method.calls if prefix + c.key in self.terminal}
        if not failed:
            return
        keep = still_needed(f.method, available, failed, pieces)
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
        raw: dict[str, Argument] = {}
        pieces: dict[str, Series] = {}
        ports = {p.key: p for p in f.method.outputs}
        per_object = {check.output for check in f.method.checks if check.members}
        for b in f.method.exports:
            try:
                if b.target in per_object:
                    group = exported_members(self.series, f.path, available, b)
                    if group is not None:
                        pieces[b.target] = group
                        continue
                raw[b.target] = bind(available, b, ports[b.target], "return")
            except Wait as exc:
                self.out.waiting[f"{f.path}:{b.target}"] = exc.why
        self.withdraw_unused(f, available, pieces)
        return self.review_outputs(f, raw, pieces)
