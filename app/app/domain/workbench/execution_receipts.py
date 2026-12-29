"""Run-scoped statements. Only the adapter interprets native evidence."""

from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    model_validator,
)

from app.domain.workbench.capabilities import CapabilityError, digest

Revision = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9./_:-]{0,127}$")]
Fingerprint = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Receipt(BaseModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", revalidate_instances="always"
    )


class ExecutionTarget(Receipt):
    endpoint: str = Field(min_length=1)
    revision: Revision

    @property
    def key(self) -> str:
        return digest([self.endpoint.rstrip("/"), self.revision])


class RunReceipt(Receipt):
    run_id: UUID
    executor_digest: Fingerprint

    def for_run(self, run: UUID | str, key: str) -> Self:
        if self.run_id != UUID(str(run)) or self.executor_digest != key:
            raise CapabilityError("Execution receipt does not belong to this run")
        return type(self).model_validate(self)


class Delivery(RunReceipt):
    state: Literal["running", "finished", "failed", "absent"]
    result: dict[str, Any] | None = None
    error: str | None = None

    @model_validator(mode="after")
    def complete(self) -> Self:
        if (self.state == "finished") != (self.result is not None):
            raise ValueError("A completed delivery requires its own result")
        if self.error and self.state != "failed":
            raise ValueError("Unexpected delivery error")
        return self


class Measurement(Receipt):
    state: Literal["not_started", "running", "ended"]
    unit: Revision
    started_at: AwareDatetime | None = None
    finished_at: AwareDatetime | None = None
    evidence: dict[str, JsonValue] = Field(min_length=1, max_length=64)
    evidence_digest: Fingerprint

    @model_validator(mode="after")
    def verified(self) -> Self:
        if digest(self.evidence) != self.evidence_digest:
            raise ValueError("Execution evidence changed")
        if (self.started_at is None) != (self.state == "not_started") or (
            (self.finished_at is not None) != (self.state == "ended")
        ):
            raise ValueError("Usage is inconsistent with its interval")
        if self.finished_at and self.started_at and self.finished_at < self.started_at:
            raise ValueError("Negative usage")
        return self


class Usage(RunReceipt, Measurement):
    """Live statement from the executor selected before dispatch."""


class BilledUsage(Measurement):
    """Read-only accounting statement bound to the exact approved quote."""

    run_id: UUID
    quote_digest: Fingerprint

    @classmethod
    def record(cls, usage: Usage, quote: object) -> Self:
        return cls.model_validate(
            {
                **usage.model_dump(exclude={"executor_digest"}),
                "quote_digest": digest(quote),
            }
        )


def funding_proof(usage: dict[str, Any]) -> str:
    """Funding attests the original metering facts, independent of their projection."""
    if "stage" in usage:
        return digest(usage)
    reading = BilledUsage.model_validate(usage["meter"])
    return digest({**usage, "meter": reading.evidence})


def execution_key(detail: dict[str, Any]) -> str:
    key = (
        (detail.get("script_quote") or {}).get("executor_digest")
        if detail.get("execution_kind") != "skill_script"
        else detail.get("script_executor_digest")
    )
    if not key:
        raise CapabilityError("Missing approved executor revision")
    return key


def check_target(target: ExecutionTarget, detail: dict[str, Any]) -> None:
    if target.key != execution_key(detail):
        raise CapabilityError("The original execution service revision is required")


def unstarted(evidence: dict[str, Any]) -> bool:
    return (
        "stage" in evidence
        or BilledUsage.model_validate(evidence["meter"]).state == "not_started"
    )
