"""An approved inference without a workspace, attached files or tool authority."""

from typing import Any, ClassVar, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError

from app.domain.organization_delivery import ORGANIZE
from app.domain.workbench.capabilities import CapabilityError, digest

SERVICE_ANSWER = "service-answer"
MCP_WORDING = "mcp-wording"
PROGRAM_ASSISTANCE = "program-assist"
SKILL_SUGGESTIONS = "skill-suggest"
BOUNDED_TURNS = (
    SERVICE_ANSWER,
    MCP_WORDING,
    PROGRAM_ASSISTANCE,
    SKILL_SUGGESTIONS,
    ORGANIZE,
)


def same_turn(first, second):
    """Other callers have their own policies. Neither side may impersonate a bounded turn."""
    return first == second or (
        first not in BOUNDED_TURNS and second not in BOUNDED_TURNS
    )


class BoundedTurn(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    origin: ClassVar[str]
    owner: UUID
    sandbox: UUID
    version: Literal["1"] = "1"
    quote: dict[str, Any]

    @property
    def request_id(self) -> UUID:
        raise NotImplementedError

    def task_columns(self):
        document = self.model_dump(mode="json")
        return dict(
            pack_snapshot=document,
            pack_source=self.origin,
            pack_digest=digest(document),
        )

    @classmethod
    def load(cls, task):
        try:
            snap = cls.model_validate(task["pack_snapshot"])
        except ValidationError as exc:
            raise CapabilityError("Invalid bounded turn") from exc
        if (
            any(task[key] != val for key, val in snap.task_columns().items())
            or str(snap.owner) != str(task["owner_actor_id"])
            or task.get("profile_id") != snap.origin
            or task.get("profile_version") != snap.version
            or str(snap.request_id) != task["idempotency_key"]
        ):
            raise CapabilityError("Instruction does not match its original approval")
        return snap
