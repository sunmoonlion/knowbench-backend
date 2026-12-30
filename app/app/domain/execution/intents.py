"""Construct the original intent, or a separately authorized computation attempt."""

from typing import TYPE_CHECKING

from .changes import RECOMPUTE
from .flow import Wait
from .records import Invocation
from .reuse import retained

if TYPE_CHECKING:
    from .runtime import Frame, Run


def intent(run: "Run", f: "Frame") -> tuple[Invocation, bool]:
    m = f.method
    assert m.tool
    last = run.sent.get(f.path)
    args = tuple(f.inputs[p.key] for p in m.inputs)
    if last:
        if last.chain != f.chain:
            raise Wait("use_changed")
        retry = any(r.action == last.fingerprint() for r in run.log.retries)
        revised = last.arguments != args or last.dependencies != f.causes
        if not retry and (
            not revised or (last.dependencies == f.causes and retained(run, last, args))
        ):
            return last, False
        if last.attempt >= m.max_attempts:
            raise Wait("attempt_limit")
        if revised:
            if not run.log.amendments:
                raise Wait("changed_request")
            fact = run.receipts.get(last.fingerprint())
            if not fact or fact.outcome == "unknown" or fact.charge is None:
                raise Wait("reconcile_original")
            if not run.issued[f.path].recomputable:
                raise Wait("effect_not_repeatable")
    rule_ids = (*f.approvals, *m.approvals, *run.auth.extra_approvals)
    change = None
    if run.log.amendments:
        # An input correction may activate a different branch or add objects.
        # Never silently authorize a newly reachable action either.
        if m.tool not in run.auth.recomputable or not run.auth.may_amend:
            raise Wait("recompute_forbidden")
        change = run.change
        rule_ids = (*rule_ids, RECOMPUTE)
    return Invocation(
        commission=run.token,
        path=f.path,
        method=m.version,
        implementation=m.tool,
        attempt=last.attempt + 1 if last else 1,
        arguments=args,
        dependencies=f.causes,
        chain=f.chain,
        required=m.rights,
        approvals=tuple(dict.fromkeys(rule_ids)),
        reserve=m.reserve,
        currency=m.limits.currency,
        amendment=change,
    ), True
