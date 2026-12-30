"""Domain records for one commission. Authority comes from the host, not the model."""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from app.domain.method_contract.capacity import Capacity
from app.domain.method_contract.model import (
    Closed,
    Digest,
    Fee,
    Key,
    Right,
    Version,
    distinct,
)
from app.domain.method_contract.values import Evidence, Value

Path = Annotated[str, Field(min_length=1, max_length=4096)]
Instant = Annotated[int, Field(ge=0)]
type Use = Literal["bind", "branch", "return", "deliver"]


class Commission(Closed, frozen=True):
    identity: Key
    owner: Key
    purpose: Key
    version: Version
    definition: Digest
    currency: Key
    limit: Fee


class Access(Closed, frozen=True):
    """Current facts for this single commission, supplied by trusted application code."""

    commission: Key
    owner: Key
    authorization: Key
    capacity: Capacity
    versions: tuple[Version, ...]
    rights: tuple[Right, ...]
    allowed_inputs: tuple[Key, ...]
    allowed_outputs: tuple[Key, ...]
    withheld_items: tuple[tuple[Key, Key], ...] = ()
    expires: Instant
    denied_paths: tuple[Path, ...] = ()
    revoked_products: tuple[Digest, ...] = ()
    denied_sources: tuple[Version, ...] = ()
    extra_approvals: tuple[Key, ...] = ()


class Argument(Closed, frozen=True):
    value: Value
    # Exact upstream accepted products or original caller receipts.
    origins: tuple[Digest, ...] = Field(min_length=1)
    uses: tuple[Use, ...]


class Input(Closed, frozen=True):
    receipt: Key
    value: Value


class Invocation(Closed, frozen=True):
    commission: Digest
    path: Path
    method: Version
    implementation: Version
    attempt: int = Field(ge=1, le=3)
    arguments: tuple[Argument, ...]
    dependencies: tuple[Digest, ...]
    required: tuple[Right, ...]
    approvals: tuple[Key, ...]
    reserve: Fee
    currency: Key


class Approval(Closed, frozen=True):
    receipt: Key
    action: Digest
    rule: Key
    authorization: Key
    expires: Instant


class Dispatch(Closed, frozen=True):
    invocation: Invocation
    capacity_revision: Key
    authorization: Key
    approvals: tuple[Key, ...]
    at: Instant


class Citation(Closed, frozen=True):
    """Trusted material inventory. Never copied from a candidate reply."""

    key: Key
    evidence: Evidence
    row: Key | None = None
    column: Key | None = None
    coverage: bool = False


class Receipt(Closed, frozen=True):
    """A transport fact. Timeout or lost connection never proves failure."""

    receipt: Key
    action: Digest
    path: Path
    attempt: int = Field(ge=1, le=3)
    implementation: Version
    outcome: Literal["unknown", "successful", "failed", "no_effect"]
    currency: Key
    charge: Fee | None = None
    artifact: Digest | None = None
    inventory: tuple[Citation, ...] = Field(default=(), max_length=4096)

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (self.artifact is not None) != (self.outcome == "successful"):
            raise ValueError("artifact only for successful operation")
        distinct(self.inventory)
        if self.inventory and self.outcome != "successful":
            raise ValueError("no material references without source artifact")
        if self.outcome == "unknown" and self.charge is not None:
            raise ValueError("unknown action retains its reservation")
        return self


class Missing(Closed, frozen=True):
    key: Key
    reason: Literal["incomplete", "conflict", "unreadable", "not_applicable"]


class Candidate(Closed, frozen=True):
    """Only this shape may arrive through the final structured output channel."""

    values: tuple[Value, ...] = Field(default=(), max_length=64)
    missing: tuple[Missing, ...] = Field(default=(), max_length=64)

    @model_validator(mode="after")
    def separate(self) -> Self:
        distinct(tuple(x.key for x in (*self.values, *self.missing)))
        return self


class Correction(Closed, frozen=True):
    receipt: Key
    previous: Digest
    authorization: Key


class Submission(Closed, frozen=True):
    action: Digest
    receipt: Key
    artifact: Digest
    candidate: Candidate
    correction: Correction | None = None


class Examination(Closed, frozen=True):
    object_id: Key | None = None
    commission: Digest
    path: Path
    method: Version
    rule: Version
    value: Value
    origins: tuple[Digest, ...] = Field(min_length=1)


class Verdict(Closed, frozen=True):
    """Separate, authoritative decision on one exact candidate for explicit uses."""

    receipt: Key
    examination: Digest
    rule: Version
    evidence: Digest
    permitted: tuple[Use, ...]
    expires: Instant


class Product(Closed, frozen=True):
    examination: Examination
    verdict: Verdict


class Delivery(Closed, frozen=True):
    commission: Digest
    method: Version
    output: Key
    object_id: Key | None
    product: Digest

    @classmethod
    def of(cls, p: Product) -> Self:
        item = p.examination
        if item.path != "root":
            raise ValueError("only a root delivery can be signed")
        return cls(
            commission=item.commission,
            method=item.method,
            output=item.value.key,
            object_id=item.object_id,
            product=p.fingerprint(),
        )


class Signoff(Closed, frozen=True):
    target: Delivery
    receipt: Key


class Control(Closed, frozen=True):
    receipt: Key
    action: Literal["pause", "resume", "stop"]


class Retry(Closed, frozen=True):
    action: Digest
    receipt: Key


class Journal(Closed, frozen=True):
    """Trusted application snapshot. Save with compare-and-swap before any send."""

    commission: Commission
    revision: int = Field(default=0, ge=0)
    inputs: tuple[Input, ...] = ()
    controls: tuple[Control, ...] = ()
    approvals: tuple[Approval, ...] = ()
    dispatches: tuple[Dispatch, ...] = ()
    receipts: tuple[Receipt, ...] = ()
    retries: tuple[Retry, ...] = ()
    submissions: tuple[Submission, ...] = ()
    products: tuple[Product, ...] = ()
    signoffs: tuple[Signoff, ...] = ()

    @property
    def active(self) -> bool:
        return not self.controls or self.controls[-1].action == "resume"

    def charges(self) -> tuple[int, int]:
        latest = {r.action: r for r in self.receipts}
        paid = held = 0
        for d in self.dispatches:
            r = latest.get(d.invocation.fingerprint())
            if r and r.charge is not None:
                paid += r.charge
            else:
                held += d.invocation.reserve
        return paid, held
