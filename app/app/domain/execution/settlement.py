"""Reconcile individual use agreements without releasing unresolved actions."""

from .admission import Refused
from .records import Journal, Settlement


def check_settlement(j: Journal, item: Settlement) -> None:
    c = j.commission
    term = next((t for t in c.terms if t.site == item.site), None)
    if (
        not term
        or c.fingerprint() != item.commission
        or c.currency != item.currency
        or term.entitlement.agreement != item.agreement
        or j.activated().get(item.site) != item.reservation
        or item.amount != (term.fee if item.outcome == "paid" else 0)
    ):
        raise Refused("wrong_settlement")
    if item.outcome == "released":
        latest = {r.action: r for r in j.receipts}
        effects = (
            latest.get(d.invocation.fingerprint())
            for d in j.dispatches
            if d.methods[1].use.site[0] == item.site
        )
        if (
            not j.controls
            or j.controls[-1].action != "stop"
            or any(not r or r.outcome != "no_effect" or r.charge != 0 for r in effects)
        ):
            raise Refused("use_still_pending")
