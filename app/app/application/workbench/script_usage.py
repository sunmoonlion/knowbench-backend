"""Read the original container meter independently of the program's business outcome."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.application.workbench.script_budget import cost_proof
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.source_tasks import PROGRAM_TASKS, SourceTask


class ScriptUsage(BaseModel):
    """Shared evidence contains no price, private material, or provider identifiers."""

    model_config = ConfigDict(extra="forbid", strict=True)
    stop_requested: bool
    container: Literal["pending", "ended", "not_started"]
    seconds: str | None = Field(pattern=r"^(?:0|[1-9][0-9]?)(?:\.[0-9]{1,6})?$")

    @model_validator(mode="after")
    def validate_seconds(self):
        if (self.container == "pending") != (self.seconds is None) or (
            self.container == "not_started" and self.seconds != "0"
        ):
            raise ValueError("Inconsistent container state and duration")
        return self


@dataclass(frozen=True)
class MeterReading:
    usage: ScriptUsage
    debit: Decimal | None


async def _subject(repo, task, attempt, call):
    if task["pack_source"] in PROGRAM_TASKS:
        return {"script_quote": SourceTask.load(task).quote}
    if (
        not call.get("interaction_id")
        or call["detail"]["execution_kind"] != "formal_script"
    ):
        raise ValueError("No approved script action")
    interaction = await repo.get_interaction(
        str(call["interaction_id"]), owner_actor_id=str(task["owner_actor_id"])
    )
    if (
        str(interaction["session_id"]) != str(task["session_id"])
        or str(interaction["task_id"]) != str(task["id"])
        or str(interaction["attempt_id"]) != str(attempt["id"])
        or interaction["kind"] != "tool_approval"
        or interaction["subject_digest"] != call["digest"]
    ):
        raise ValueError("Script approval belongs to another attempt")
    return interaction["prompt"]["subject"]


async def script_reading(repo, task, attempt, call) -> MeterReading | None:
    """Requires a call checked by operation_evidence for this exact attempt."""
    if (
        not call
        or call["detail"].get("execution_kind")
        not in ("registry_script", "formal_script")
        or call["status"] not in ("dispatching", "unknown", "failed", "succeeded")
    ):
        return None
    result = call["detail"].get("result")
    stop = isinstance(result, dict) and result.get("stop_requested") is True
    try:
        subject = await _subject(repo, task, attempt, call)
        proof = await cost_proof(
            repo, call, subject, allow_unstarted=call["status"] in ("failed", "unknown")
        )
        if proof["quote"]["currency"] != task["budget"]["currency"]:
            raise ValueError("Script meter and task currencies differ")
        evidence = proof["usage"]
        started = "stage" not in evidence and "reason" not in evidence["meter"]
        usage = ScriptUsage(
            stop_requested=stop,
            container="ended" if started else "not_started",
            seconds=evidence["seconds"] if started else "0",
        )
        return MeterReading(usage, Decimal(proof["amount"]))
    except (
        WorkbenchError,
        ValueError,
        ArithmeticError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return MeterReading(
            ScriptUsage(stop_requested=stop, container="pending", seconds=None), None
        )
