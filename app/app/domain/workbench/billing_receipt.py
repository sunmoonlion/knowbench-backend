"""Owner-visible references to acknowledged usage. Never expose the underlying meter."""

from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError

from app.domain.billing_usage import UsageAck
from app.domain.workbench.capabilities import digest


class BillingReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: UUID
    currency: Literal["CNY", "USD"]
    kind: Literal["conversation", "instruction", "script"]
    occurred: AwareDatetime


def verified_receipt(row: dict) -> BillingReceipt | None:
    try:
        ack = UsageAck.model_validate(row["ack"])
        fact = row["fact"]
        if ack.reference != row["ref"] or ack.evidence != digest(
            [fact["kind"], str(row["ref"]), fact["stream"]]
        ):
            return None
        script = fact["kind"] == "script"
        if ack.nature == "unverified":
            if script:
                return None
        elif (
            ack.nature != ("runtime_estimate" if script else "provider_estimate")
            or ack.amount is None
            or Decimal(ack.amount) != Decimal(fact["estimate"])
        ):
            return None
        return BillingReceipt(
            reference=ack.reference,
            currency=fact["currency"],
            kind=fact["kind"],
            occurred=row["occurred"],
        )
    except (KeyError, ValidationError, ArithmeticError, TypeError):
        return None
