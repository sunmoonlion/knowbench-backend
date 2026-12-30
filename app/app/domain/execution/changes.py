"""Pure re-evaluation of consumption. A preview never authorizes a new effect."""

from collections import defaultdict, deque
from typing import TYPE_CHECKING

from .provenance import read_inputs
from .records import Impact, ImpactLine, Input

if TYPE_CHECKING:
    from .runtime import Run


RECOMPUTE = "sunmoon.recompute"


def _affected(run: "Run", replacements: tuple[Input, ...]) -> set[str]:
    j = run.log
    before = read_inputs(j.input_history)
    after = read_inputs((*j.input_history, *replacements))
    affected = {
        r
        for key, old in before.items()
        for r in set(old.origins) - set(after[key].origins)
    }
    # Only edges actually taken on this commission count. The same predicate,
    # input and child can be used in several places and must fan out to all.
    consumers: dict[str, set[str]] = defaultdict(set)
    for sent in j.dispatches:
        inv = sent.invocation
        key = inv.fingerprint()
        for fact in inv.dependencies:
            consumers[fact].add(key)
        for arg in inv.arguments:
            for fact in arg.origins:
                consumers[fact].add(key)
    for action, proofs in run.out.reused.items():
        for proof in proofs:
            consumers[proof].add(action)
    for receipt in j.receipts:
        consumers[receipt.action].add(receipt.fingerprint())
    for product in j.products:
        proof = product.fingerprint()
        for fact in product.examination.origins:
            consumers[fact].add(proof)
    todo = deque(affected)
    while todo:
        for ref in consumers.get(todo.popleft(), ()):
            if ref not in affected:
                todo.append(ref)
                affected.add(ref)
    return affected


def preview(run: "Run", prospective: "Run", replacements: tuple[Input, ...]) -> Impact:
    j = run.log
    a = run.auth
    affected = _affected(run, replacements)
    unsettled = set(run.out.unsettled) | set(run.out.outstanding)
    unresolved = tuple(sorted(unsettled & affected))
    lines = []
    for d in j.dispatches:
        inv = d.invocation
        if run.sent[inv.path] != inv:
            continue
        ref = inv.fingerprint()
        reserve = 0
        if ref in unsettled:
            state, reason = "review", "original_receipt"
        elif ref not in run.observed:
            state, reason = "review", "current_use_unverified"
        elif ref not in affected:
            state, reason = "reuse", "same_dependencies"
        elif not d.recomputable or inv.implementation not in a.recomputable:
            state, reason = "decision", "effect_not_repeatable"
        elif inv.attempt >= run.methods[inv.method].max_attempts:
            state, reason = "decision", "attempt_limit"
        else:
            state, reason = "recalculate", "consumed_change"
            reserve = inv.reserve
        lines.append(
            ImpactLine(
                kind="action",
                original=ref,
                path=inv.path,
                disposition=state,
                reason=reason,
                reserve=reserve,
            )
        )
    for path, planned in prospective.planned.items():
        if path in run.sent or run.planned.get(path) == planned:
            continue
        lines.append(
            ImpactLine(
                kind="new_action",
                original=planned.fingerprint(),
                path=path,
                disposition="decision",
                reason="new_selection",
                reserve=planned.reserve,
            )
        )
    signatures: dict[str, list[str]] = defaultdict(list)
    for s in j.signoffs:
        signatures[s.target.product].append(s.receipt)
    for product in j.products:
        ref = product.fingerprint()
        check = product.examination
        if ref not in run.accepted:
            state, reason = "review", "prior_or_unverified"
        elif ref not in affected:
            state, reason = "reuse", "same_dependencies"
        elif ref in signatures:
            state, reason = "decision", "sign_new_delivery"
        else:
            state, reason = "recalculate", "check_again"
        lines.append(
            ImpactLine(
                kind="product",
                original=ref,
                path=check.path,
                output=check.value.key,
                object_id=check.object_id,
                disposition=state,
                reason=reason,
                signoffs=tuple(signatures[ref]),
            )
        )
    return Impact(
        journal=j.fingerprint(),
        access=a.fingerprint(),
        inputs=tuple(i.fingerprint() for i in replacements),
        lines=tuple(lines),
        unresolved=unresolved,
        currency=j.commission.currency,
        available=max(0, run.limit - run.out.paid - run.out.reserved),
    )
