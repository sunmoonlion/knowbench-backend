"""Single-operation approval. Reconstruct the input from the live definition at dispatch."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from app.domain.workbench.bounded_turn import MCP_WORDING, BoundedTurn
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.operation_labels import Wording

Hash = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MaintenanceGrant(Closed):
    """Deployment supplied by the platform budget owner. Never taken from a request."""

    grant_id: UUID
    owner: UUID
    sandbox: UUID
    credential_id: UUID
    credential_revision: int = Field(strict=True, ge=1)
    provider: str = Field(min_length=1, max_length=128)
    model: str = Field(min_length=1, max_length=128)
    base_url: str = Field(min_length=1, max_length=2048)
    currency: Literal["CNY"]
    maximum: Decimal = Field(gt=0, decimal_places=6, max_digits=18)
    valid_from: AwareDatetime
    expires: AwareDatetime

    def allows(self, when: datetime):
        return self.valid_from <= when < self.expires


class Target(Closed):
    revision: int = Field(strict=True, ge=1)
    name: str = Field(min_length=1, max_length=128)
    descriptor_digest: Hash


class Approval(Target):
    operation_id: UUID
    basis: Hash


class Offer(Closed):
    basis: Hash
    description: str
    role: Literal["executor"]
    version: str
    provider: str
    model: str
    connection: str
    destination: str
    maximum: str
    currency: Literal["CNY"]
    price_as_of: str
    payer: Literal["personal_external"]


class WordingReceipt(Closed):
    revision: int
    operation_id: UUID
    task_id: UUID
    attempt_id: UUID | None
    state: Literal[
        "queued", "processing", "unconfirmed", "saved", "unchanged", "failed"
    ]
    meter: Literal["not_called", "pending", "measured"]
    estimated: str | None
    currency: Literal["CNY"]
    maximum: str
    provider: str
    model: str
    tokens: dict[str, int] | None
    request_time: datetime


def identity(service, environment, target: Target, owner=None, account=None):
    parts = [service, environment, target.name, target.descriptor_digest]
    if account:
        parts.extend([owner, account, target.revision])
    return digest([str(x) for x in parts])


class WordingTurn(BoundedTurn):
    origin = MCP_WORDING
    request: Approval
    service: UUID
    environment: str
    service_basis: Hash
    account: UUID | None
    grant_id: UUID | None
    grant_basis: Hash | None
    scope: Hash

    @property
    def request_id(self):
        return self.request.operation_id

    def job(self, description):
        return {
            "purpose": MCP_WORDING,
            "input": {"name": self.request.name, "description": description},
            "output_schema": {
                "type": "object",
                "properties": {
                    key: {"type": "string"} for key in ("title", "purpose", "category")
                },
                "required": ["title", "purpose", "category"],
                "additionalProperties": False,
            },
        }

    def validate_output(self, output):
        if isinstance(output, dict) and output == {
            "title": "",
            "purpose": "",
            "category": "",
        }:
            return None
        try:
            return Wording.model_validate(output)
        except ValidationError:
            raise CapabilityError("Invalid operation explanation") from None
