"""Select editions using the commissioned rule and a trusted, scoped catalog reply.

Times are absolute epoch seconds. The original cutoff zone is kept for review.
Discovery, receipt and the effective date never stand in for public disclosure.
"""

from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, model_validator

from app.domain.method_contract.model import (
    Closed,
    Digest,
    Key,
    ReadingPolicy,
    SelectionMode,
    Version,
    distinct,
)

type Moment = Annotated[int, Field(ge=0)]


class Cycle(Closed, frozen=True):
    subscription: Key
    number: Key
    delivery_revision: Key


class ReadRequest(Closed, frozen=True):
    commission: Digest
    use: Digest
    path: str = Field(min_length=1, max_length=4096)
    method: Version
    direction: Literal["input", "output"]
    port: Key
    column: Key | None = None
    source: Key
    scope: Digest
    period: Key
    object_id: Key | None = None
    mode: SelectionMode
    at: Moment
    timezone: str = Field(min_length=1, max_length=96)
    revision: Key | None = None
    cycle: Cycle | None = None

    @model_validator(mode="after")
    def precise(self) -> Self:
        try:
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("unknown cutoff zone") from exc
        if (self.mode == "fixed") != (self.revision is not None):
            raise ValueError("specify an edition only for a fixed request")
        if (self.mode == "subscription") != (self.cycle is not None):
            raise ValueError("specify the exact delivery for a subscription")
        return self


class Edition(Closed, frozen=True):
    version: Version
    initial: bool
    disclosed: Moment | None
    discovered: Moment
    effective: Moment | None
    withdrawn: Moment | None = None
    replaces: Key | None = None
    obtained: Moment | None
    formats: tuple[Key, ...] = Field(max_length=32)
    locations: tuple[Key, ...] = Field(max_length=4096)

    @model_validator(mode="after")
    def consistent(self) -> Self:
        distinct(self.formats)
        distinct(self.locations)
        if self.replaces == self.version.revision or (self.initial and self.replaces):
            raise ValueError("invalid correction")
        return self


class DeliveryFact(Closed, frozen=True):
    cycle: Cycle
    complete: bool
    member: Key
    version: Version


class CatalogReply(Closed, frozen=True):
    """A verified check over this request's source, scope, period and member."""

    request: Digest
    evidence: Digest
    checked: Moment
    # Last instant continuously evidenced for the whole request, or unknown.
    covered_through: Moment | None
    complete: bool
    editions: tuple[Edition, ...] = Field(max_length=512)
    delivery: DeliveryFact | None = None


class ReadGrant(Closed, frozen=True):
    receipt: Key
    request: Digest
    beneficiary: Key
    purpose: Key
    version: Version
    formats: tuple[Key, ...]
    locations: tuple[Key, ...] = Field(min_length=1, max_length=4096)
    expires: Moment


class Reading(Closed, frozen=True):
    receipt: Key
    request: ReadRequest
    policy: ReadingPolicy
    edition: Edition
    selected_at: Moment
    checked: Moment
    covered_through: Moment | None
    authority: Key
    evidence: Digest
    catalog: Digest
    delivery: DeliveryFact | None


class Unavailable(ValueError):
    pass


def _current(q: ReadRequest, facts: CatalogReply, rule: ReadingPolicy) -> list[Edition]:
    if not facts.complete:
        raise Unavailable("coverage_incomplete")
    through = facts.covered_through
    if q.mode == "latest":
        assert rule.max_age_seconds is not None
        if through is None or through + rule.max_age_seconds < q.at:
            raise Unavailable("freshness_unknown")
    elif through is None or through < q.at:
        raise Unavailable("cutoff_not_checked")
    eligible = []
    for item in facts.editions:
        if item.disclosed is None:
            raise Unavailable("disclosure_unknown")
        if item.disclosed > q.at or (rule.initial_only and not item.initial):
            continue
        if item.effective is None:
            raise Unavailable("effective_time_unknown")
        if item.effective <= q.at and (item.withdrawn is None or item.withdrawn > q.at):
            eligible.append(item)
    replaced = {e.replaces for e in eligible}
    return [item for item in eligible if item.version.revision not in replaced]


def select(
    q: ReadRequest, facts: CatalogReply, rule: ReadingPolicy, now: int
) -> Edition:
    if (
        q.mode not in rule.modes
        or (rule.source and rule.source != q.source)
        or (rule.fixed_revision and rule.fixed_revision != q.revision)
        or q.at > now
        or facts.checked > now
        or facts.request != q.fingerprint()
    ):
        raise Unavailable("wrong_selection")
    if facts.covered_through is not None and facts.covered_through > facts.checked:
        raise Unavailable("invalid_catalog")
    if len({e.version for e in facts.editions}) != len(facts.editions) or any(
        e.version.method != q.source or e.discovered > facts.checked
        for e in facts.editions
    ):
        raise Unavailable("invalid_catalog")
    if q.mode == "subscription":
        receipt = facts.delivery
        if (
            not receipt
            or not receipt.complete
            or receipt.cycle != q.cycle
            or receipt.member != q.object_id
        ):
            raise Unavailable("delivery_not_ready")
        found = [e for e in facts.editions if e.version == receipt.version]
    elif q.mode == "fixed":
        found = [e for e in facts.editions if e.version.revision == q.revision]
    else:
        found = _current(q, facts, rule)
    if len(found) != 1:
        raise Unavailable("ambiguous_or_missing_edition")
    edition = found[0]
    if rule.initial_only and (not edition.initial or edition.disclosed is None):
        raise Unavailable("not_original_disclosure")
    if edition.obtained is None or edition.obtained > now:
        raise Unavailable("missing_material")
    if not set(rule.formats) <= set(edition.formats) or not edition.locations:
        raise Unavailable("missing_read_format")
    return edition


class ReadUse(Closed, frozen=True):
    port: Key
    object_id: Key | None
    column: Key | None
    reading: Key
    grant: Key
    location: Key
    version: Version
    formats: tuple[Key, ...]
