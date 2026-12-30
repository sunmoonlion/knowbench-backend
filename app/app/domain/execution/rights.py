"""Consume application evidence. Never buy, reserve, release or debit here."""

from typing import TYPE_CHECKING, Literal, Self

from pydantic import Field, model_validator

from app.domain.method_contract.model import Closed, Digest, Fee, Key, Version, distinct

if TYPE_CHECKING:
    from .records import Access, Journal


class Entitlement(Closed, frozen=True):
    """Original use agreed for this version. Included uses refer to their package."""

    kind: Literal["own", "licensed", "per_use", "included"]
    reference: Key
    registration: Key
    agreement: Key | None = None

    @model_validator(mode="after")
    def terms(self) -> Self:
        if (self.kind == "per_use") != (self.agreement is not None):
            raise ValueError("only a per-use entitlement has a usage agreement")
        return self


class ThisPlan(Closed, frozen=True):
    """The order itself supplies no method registration or package rights."""

    kind: Literal["instant"]
    adoption: Digest
    preparation: Digest
    confirmation: Key
    facts_until: int | None = Field(ge=0)


class StepTerms(Closed, frozen=True):
    site: Key
    method: Version
    entitlement: Entitlement
    fee: Fee

    @model_validator(mode="after")
    def individual(self) -> Self:
        if self.entitlement.kind == "included":
            raise ValueError("plan_cannot_bundle_rights")
        if self.entitlement.kind != "per_use" and self.fee:
            raise ValueError("unexpected_commercial_fee")
        return self


class MethodUse(Closed, frozen=True):
    """The durable identity of a use; neither elapsed time nor an attempt renews it."""

    commission: Digest
    beneficiary: Key
    method: Version
    site: tuple[Key, ...] = Field(max_length=16)
    parent: Digest | None
    entitlement: Entitlement | ThisPlan
    collection: Key | None = None
    reservation: Key | None = None

    @model_validator(mode="after")
    def scope(self) -> Self:
        kind = self.entitlement.kind
        if (
            bool(self.site) != (self.parent is not None)
            or (not self.site and kind == "included")
            or (self.site and kind == "instant")
            or (len(self.site) > 1 and kind != "included")
        ):
            raise ValueError("included rights require an exact parent and site")
        if self.entitlement.kind in ("own", "included", "instant") and self.collection:
            raise ValueError("no buyer collection of an included or owned method")
        if self.entitlement.kind != "per_use" and self.reservation:
            raise ValueError("unexpected use reservation")
        return self

    @property
    def missing(self) -> str | None:
        if self.entitlement.kind in ("licensed", "per_use") and not self.collection:
            return "collection_pending"
        if self.entitlement.kind == "per_use" and not self.reservation:
            return "reservation_pending"
        return None


class CurrentUse(Closed, frozen=True):
    """Fresh registration, permission and settlement facts from the authority."""

    use: MethodUse
    receipt: Key
    expires: int = Field(ge=0)
    # None explicitly covers this entire site. A restricted grant lists actual
    # instance paths (including stable loop identifiers), never array indices.
    paths: tuple[str, ...] | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def scoped(self) -> Self:
        if self.paths is not None:
            distinct(self.paths)
        return self


class Authority:
    """Resolve a grant only as its path becomes active."""

    def __init__(self, j: "Journal", a: "Access", now: int):
        c = j.commission
        self.pinned: dict[str, str] = {}
        for sent in j.dispatches:
            steps = sent.invocation.path.split("/")
            for n, ref in enumerate(sent.invocation.chain, 1):
                self.pinned.setdefault("/".join(steps[:n]), ref)
        self.denied = set(a.denied_paths)
        terms = {step.site: step for step in c.terms}
        # One occupancy may cover several attempts of its agreed use, never
        # another independent commercial agreement, even after a reconnect.
        reservations: dict[str, set[str]] = {}
        agreements: dict[str, set[str]] = {}
        for current in (*a.methods, *(g for d in j.dispatches for g in d.methods)):
            held = current.use
            right = held.entitlement
            if held.reservation and isinstance(right, Entitlement) and right.agreement:
                reservations.setdefault(held.reservation, set()).add(right.agreement)
                agreements.setdefault(right.agreement, set()).add(held.reservation)
        self.sites: dict[tuple[str, ...], list[CurrentUse]] = {}
        self.by_id: dict[str, CurrentUse] = {}
        key = c.fingerprint()
        if a.commission != c.identity or a.owner != c.owner or not 0 <= now < a.expires:
            return
        for grant in sorted(a.methods, key=lambda item: len(item.use.site)):
            use = grant.use
            if (
                grant.expires <= now
                or use.commission != key
                or use.beneficiary != c.beneficiary
            ):
                continue
            if use.site:
                parent = self.by_id.get(use.parent or "")
                if not parent or parent.use.site != use.site[:-1]:
                    continue
                if isinstance(parent.use.entitlement, ThisPlan):
                    step = terms.get(use.site[0])
                    if (
                        not step
                        or use.entitlement != step.entitlement
                        or use.method != step.method
                    ):
                        continue
                    if use.reservation and (
                        len(reservations[use.reservation]) != 1
                        or len(agreements[step.entitlement.agreement or ""]) != 1
                    ):
                        continue
                elif use.entitlement.kind != "included":
                    continue
            elif use.method != c.version or use.entitlement != c.entitlement:
                continue
            self.sites.setdefault(use.site, []).append(grant)
            if not use.missing:
                self.by_id[use.fingerprint()] = grant

    def check(
        self, site: tuple[str, ...], path: str, method: Version, parent: str | None
    ) -> tuple[str | None, str | None]:
        parts = path.split("/")
        if (
            not parts
            or parts[0] != "root"
            or site != tuple(k.split("[", 1)[0] for k in parts[1:])
        ):
            return None, "method_access"
        if path in self.denied:
            return None, "method_access"
        choices = [
            g.use
            for g in self.sites.get(site, ())
            if g.use.method == method
            and g.use.parent == parent
            and (g.paths is None or path in g.paths)
        ]
        if len(choices) != 1:
            return None, "method_access"
        if why := choices[0].missing:
            return None, why
        current = choices[0].fingerprint()
        if self.pinned.get(path, current) != current:
            return None, "use_changed"
        return current, None

    def permits(self, ref: str, path: str, method: Version) -> bool:
        leaf = self.by_id.get(ref)
        if not leaf or leaf.use.method != method:
            return False
        chain = [ref]
        while leaf.use.parent is not None:
            chain.append(leaf.use.parent)
            leaf = self.by_id[leaf.use.parent]
        return self.current(tuple(reversed(chain)), path)

    def current(self, chain: tuple[str, ...], path: str) -> bool:
        parts = path.split("/")
        if len(chain) != len(parts):
            return False
        parent = None
        for i, ref in enumerate(chain):
            grant = self.by_id.get(ref)
            if not grant:
                return False
            active, _ = self.check(
                grant.use.site, "/".join(parts[: i + 1]), grant.use.method, parent
            )
            if ref != active:
                return False
            parent = ref
        return True
