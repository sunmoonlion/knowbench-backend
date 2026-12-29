"""Public operation review. Evidence sets an upper bound, it grants no permission."""

from datetime import UTC, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    model_validator,
)

from app.domain.workbench.capabilities import digest
from app.domain.workbench.tool_operations import McpOperation

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Reference = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Modes(Strict):
    agent: StrictBool
    direct: StrictBool


class Evidence(Modes):
    policy: McpOperation
    # Opaque references into the operator's evidence store. Never copy its contents.
    report: Reference
    report_digest: Digest
    recovery: Reference
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def supported(self) -> Self:
        if not (self.agent or self.direct):
            raise ValueError("Declare at least one evidenced mode")
        if self.direct and (
            self.policy.effect != "read" or not self.policy.formal_execution_cost
        ):
            raise ValueError("Direct access requires a verified zero-cost read")
        return self

    def proof(self, spec) -> str:
        return digest([spec.fingerprint, self.model_dump(mode="json")])


class Filing(Strict):
    service_id: UUID
    config_digest: Digest
    rules: tuple[Evidence, ...] = Field(min_length=1, max_length=100)


class ReviewItem(Modes):
    rule_digest: Digest
    # Include the last decision even for a disabled operation to prevent stale enables.
    previous: int | None = Field(strict=True, ge=1)


class ReviewRequest(Strict):
    action: Literal["review_modes"]
    operation_id: UUID
    revision: int = Field(strict=True, ge=1)
    basis: Digest
    items: tuple[ReviewItem, ...] = Field(min_length=1, max_length=10)

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len({item.rule_digest for item in self.items}) != len(self.items):
            raise ValueError("Duplicate operation review")
        return self


class ReviewedItem(Modes):
    name: str
    rule_digest: Digest


class Receipt(Strict):
    operation_id: UUID
    service_id: UUID
    revision: int
    basis: Digest
    items: tuple[ReviewedItem, ...]
    decided_at: datetime


class ReviewOption(Strict):
    rule_digest: Digest
    version: str
    operation: str
    effect: str
    location: str
    resource_roles: list[str]
    result_fields: list[str]
    report: Reference
    report_digest: Digest
    recovery: Reference
    expires_at: AwareDatetime
    expired: bool
    zero_cost: bool
    supported: Modes
    previous: int | None
    enabled: Modes


class AdmittedOperation(McpOperation):
    """Seal the decision in new execution pins. Raw definitions keep their service digest."""

    rule_digest: Digest
    decision: int
    modes: Modes
    expires_at: AwareDatetime

    @property
    def agent_approved(self) -> bool:
        return self.modes.agent

    @property
    def direct_approved(self) -> bool:
        return self.modes.direct and super().direct_approved

    @property
    def current(self) -> bool:
        return self.expires_at > datetime.now(UTC)
