"""Operator-owned container-second prices for a single isolated execution environment."""

from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, Literal, TypedDict
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.execution_receipts import (
    BilledUsage,
    ExecutionTarget,
    Revision,
    Usage,
)
from app.domain.workbench.method_capabilities import (
    AccessRequirement,
    DataTransfer,
    McpRequirement,
)
from app.domain.workbench.registry_sources import ProgramContract

SCRIPT_MAXIMUM_SECONDS = 91

Money = Annotated[
    Decimal, Field(ge=0, max_digits=12, decimal_places=6, allow_inf_nan=False)
]


class ScriptQuote(TypedDict):
    payment: Literal["budget", "simulation"]
    environment: str
    revision: int
    currency: Literal["CNY"]
    per_container_second: str
    maximum: str
    maximum_seconds: int
    executor_digest: str
    tariff_digest: str
    evidence_reference: str
    evidence_digest: str


class ScriptTariff(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    payment: Literal["budget", "simulation"] = "budget"
    environment: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1, strict=True)
    destination: str
    provisioner_url: str = Field(min_length=1)
    executor_revision: Revision
    currency: Literal["CNY"]
    per_container_second: Money
    evidence_reference: str = Field(min_length=1, max_length=512)
    evidence_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")

    @model_validator(mode="after")
    def validate_destination(self):
        McpRequirement(url=self.destination, name="script")
        return self

    @property
    def target(self) -> ExecutionTarget:
        return ExecutionTarget(
            endpoint=self.provisioner_url, revision=self.executor_revision
        )

    def quote(self) -> ScriptQuote:
        # 90 s Job deadline plus 1 s termination grace. In excess, settlement needs reconciliation.
        return {
            "payment": self.payment,
            "environment": self.environment,
            "revision": self.revision,
            "currency": self.currency,
            "per_container_second": str(self.per_container_second),
            "maximum": str(self.per_container_second * SCRIPT_MAXIMUM_SECONDS),
            "maximum_seconds": SCRIPT_MAXIMUM_SECONDS,
            "executor_digest": self.target.key,
            "tariff_digest": digest(self.model_dump(mode="json")),
            "evidence_reference": self.evidence_reference,
            "evidence_digest": self.evidence_digest,
        }


def script_preview_matches(subject: dict, intent: dict) -> bool:
    """Check the exact inputs, source, scope and price displayed for a formal script."""
    transfer = ((intent.get("access") or {}).get("requirement") or {}).get(
        "data_transfer"
    )
    return (
        isinstance(transfer, dict)
        and transfer.get("destination")
        == intent["operation"]["data_transfer"]["destination"]
        and transfer.get("purpose") == intent.get("purpose")
        and subject.get("data_transfer") == transfer
        and subject.get("purpose") == intent.get("purpose")
        and subject.get("registered_source") == intent.get("registered_source")
        and subject.get("program_files") == intent.get("program_files")
        and subject.get("script_quote") == intent.get("script_quote")
        and digest(subject.get("arguments")) == digest(intent["arguments"])
    )


def rated_usage(quote: Mapping[str, Any], run_id: UUID | str, meter: Usage):
    if not isinstance(meter, Usage) or meter.unit != "container_second":
        raise CapabilityError("The recorded usage unit differs from the approved price")
    checked = meter.for_run(run_id, quote.get("executor_digest", ""))
    return price_record(quote, run_id, BilledUsage.record(checked, quote))


def price_record(quote: Mapping[str, Any], run_id: UUID | str, meter: BilledUsage):
    if (
        meter.run_id != UUID(str(run_id))
        or meter.unit != "container_second"
        or meter.quote_digest != digest(quote)
    ):
        raise CapabilityError("Measurement differs from the authorized call or rate")
    if meter.state == "not_started":
        return Decimal("0"), {
            "meter": meter.model_dump(mode="json"),
            "seconds": "0",
            "tariff_digest": quote["tariff_digest"],
        }
    if meter.state != "ended" or not meter.finished_at or not meter.started_at:
        raise CapabilityError("Final usage for the original execution is required")
    delta = meter.finished_at - meter.started_at
    seconds = (
        Decimal(delta.days * 86400 + delta.seconds)
        + Decimal(delta.microseconds) / 1000000
    )
    amount = (seconds * Decimal(quote["per_container_second"])).quantize(
        Decimal("0.000001"), rounding=ROUND_HALF_UP
    )
    if seconds > Decimal(quote["maximum_seconds"]) or amount > Decimal(
        quote["maximum"]
    ):
        raise CapabilityError("Container usage exceeds its approved price ceiling")
    return amount, {
        "meter": meter.model_dump(mode="json"),
        "seconds": str(seconds),
        "tariff_digest": quote["tariff_digest"],
    }


class ScriptOperation:
    capability_ref = "isolated-script"
    version = "1"
    operation = "execute"
    effect = "execute"
    resources = ()

    @classmethod
    def author_access(
        cls, tariff: ScriptTariff | None, contract: ProgramContract
    ) -> AccessRequirement | None:
        """Describe the ceiling the author must review. Grants are per execution."""
        if tariff is None:
            return None
        fields = contract.input_schema.get("properties", {})
        if not isinstance(fields, dict):
            return None
        try:
            return AccessRequirement(
                requirement_id="program-execute",
                capability_ref=cls.capability_ref,
                version=cls.version,
                operations=(cls.operation,),
                resources=(),
                data_transfer=DataTransfer(
                    destination=tariff.destination,
                    argument_fields=tuple(sorted(fields)),
                    purpose=contract.purpose,
                ),
            )
        except ValueError:
            # A version may be readable but unrepresentable as a tool permission.
            return None

    def __init__(self, tariff, registration):
        self.tariff = tariff
        self.registration = registration
        self.service_url = tariff.destination
        self.policy_digest = digest(
            [registration.tool_id, registration.descriptor_digest, tariff.quote()]
        )

    def resolve(self, arguments):
        self.registration.validate_arguments(arguments)
        return {
            "policy_digest": self.policy_digest,
            "capability_ref": self.capability_ref,
            "version": self.version,
            "operation": self.operation,
            "effect": self.effect,
            "resources": [],
            "data_transfer": {
                "destination": self.service_url,
                "arguments_digest": digest(arguments),
            },
            "script_quote": self.tariff.quote(),
        }
