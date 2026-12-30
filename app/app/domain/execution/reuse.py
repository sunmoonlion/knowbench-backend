"""Stop propagation only at a specific, independently re-certified input use."""

from typing import TYPE_CHECKING

from .records import Access, Argument, Carry, Invocation, Journal, Product
from .rights import Authority

if TYPE_CHECKING:
    from .runtime import Run


def supports(
    old: Product, new: Product, proof: Carry, access: Access, now: int
) -> bool:
    return (
        proof.authorization == access.authorization
        and "bind" in old.verdict.permitted
        and "bind" in new.verdict.permitted
        and now < min(old.verdict.expires, new.verdict.expires)
        and proof.previous not in access.revoked_products
        and old.examination.origins != new.examination.origins
        and old.examination.model_copy(update={"origins": new.examination.origins})
        == new.examination
    )


def verified(j: Journal, product: Product, access: Access, now: int) -> bool:
    """The independent authority attests the meanings, evidence and receiving use."""
    past = {p.fingerprint(): p for p in j.products}
    latest = {d.invocation.path: d.invocation for d in j.dispatches}
    actions = {i.fingerprint(): i for i in latest.values()}
    effects = {r.action: r for r in j.receipts}
    authority = Authority(j, access, now)
    for proof in product.verdict.carry:
        earlier = past.get(proof.previous)
        used = actions.get(proof.consumer)
        receipt = effects.get(proof.consumer)
        if (
            not earlier
            or not used
            or not receipt
            or receipt.outcome != "successful"
            or receipt.charge is None
            or used.path in access.denied_paths
            or not authority.current(used.chain, used.path)
            or not any(a.origins == (proof.previous,) for a in used.arguments)
            or not supports(earlier, product, proof, access, now)
        ):
            return False
    return True


def retained(run: "Run", last: Invocation, args: tuple[Argument, ...]) -> bool:
    """Only unambiguous direct inputs qualify. Never remap branch or ordering facts."""
    if not run.log.amendments or len(last.arguments) != len(args):
        return False
    action = last.fingerprint()
    reused = []
    for previous, current in zip(last.arguments, args, strict=True):
        if previous == current:
            continue
        if (
            len(previous.origins) != 1
            or len(current.origins) != 1
            or previous.model_copy(update={"origins": current.origins}) != current
        ):
            return False
        origin = previous.origins[0]
        new = current.origins[0]
        p = run.accepted.get(new)
        old = run.history.get(origin)
        if (
            not p
            or not old
            or not any(
                claim.previous == origin
                and claim.consumer == action
                and supports(old, p, claim, run.auth, run.now)
                for claim in p.verdict.carry
            )
        ):
            return False
        reused.append(new)
    if not reused:
        return False
    run.out.reused[action] = tuple(reused)
    return True
