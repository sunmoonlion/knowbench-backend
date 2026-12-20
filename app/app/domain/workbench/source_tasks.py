"""Owner-approved, immutable workbench tasks for standalone source revisions."""

from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, ValidationError, field_validator

from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.formal_method_execution_generated import (
    bounded_json,
)
from app.domain.workbench.formal_method_generated import Digest, Strict
from app.domain.workbench.registry_sources import RegisteredSource
from app.domain.workbench.script_contract_generated import ProgramImage

PACK_SOURCE = "registry-source"


class SourceTaskInput(Strict):
    source_id: UUID
    version: int = Field(ge=1, le=2147483647, strict=True)
    digest: Digest
    arguments: dict[str, Any]
    budget_limit: Decimal = Field(gt=0, max_digits=12, decimal_places=6)

    @field_validator("arguments")
    @classmethod
    def bounded_arguments(cls, value):
        bounded_json(value)
        return value


class SourceTaskConfirmation(SourceTaskInput):
    approval_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    idempotency_key: str = Field(min_length=8, max_length=128)


class SourceTask(Strict):
    runtime_contract: Literal["knowbench/registry-source-task/v1"] = (
        "knowbench/registry-source-task/v1"
    )
    source: RegisteredSource
    program_epoch: int = Field(
        default=0, ge=0, strict=True, exclude_if=lambda value: value == 0
    )
    program_image: ProgramImage | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    arguments: dict[str, Any]
    budget_limit: Decimal
    quote: dict[str, Any]
    owner: UUID
    session_id: UUID

    @property
    def version(self):
        return str(self.source.version)

    def approved_input(self) -> dict:
        return {
            "source": self.source.model_dump(mode="json"),
            "approval_digest": self.task_columns()["pack_digest"],
        }

    def script_intent(self, approval_digest: str) -> dict:
        return {
            "execution_kind": "registry_script",
            **(
                {"program_image": self.program_image.model_dump(mode="json")}
                if self.program_image
                else {}
            ),
            "script_quote": self.quote,
            "source": self.source.model_dump(mode="json"),
            "approval_digest": approval_digest,
        }

    def matches_script_call(self, task: dict, call: dict) -> bool:
        """Only the result and cleanup state may change after approval."""
        detail = call.get("detail")
        if not isinstance(detail, dict):
            return False
        approved = self.script_intent(task["pack_digest"])
        actual = {
            k: v
            for k, v in detail.items()
            if k not in {"result", "script_cleanup_pending"}
        }
        return call["digest"] == digest([str(task["id"]), approved]) and digest(
            actual
        ) == digest(approved)

    def task_columns(self):
        document = self.model_dump(mode="json")
        return {
            "pack_source": PACK_SOURCE,
            "pack_snapshot": document,
            "pack_digest": digest(document),
        }

    @classmethod
    def load(cls, task):
        if (
            task["pack_source"] != PACK_SOURCE
            or digest(task["pack_snapshot"]) != task["pack_digest"]
        ):
            raise CapabilityError("Registered source task snapshot changed")
        try:
            snap = cls.model_validate(task["pack_snapshot"])
        except ValidationError as exc:
            raise CapabilityError("Invalid registered source task") from exc
        if str(snap.owner) != str(task["owner_actor_id"]) or str(
            snap.session_id
        ) != str(task["session_id"]):
            raise CapabilityError("Source task belongs to another owner or session")
        return snap
