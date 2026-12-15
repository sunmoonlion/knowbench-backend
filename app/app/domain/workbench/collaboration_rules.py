"""Terms attached to an original assignment. They never confer dispatch authority."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.workbench.capabilities import CapabilityError

Mode = Literal["on_demand", "single"]


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    mode: Mode
    allow_requests: bool

    @model_validator(mode="after")
    def no_requests_when_single(self):
        if self.mode == "single" and self.allow_requests:
            raise ValueError("a solo agent cannot request help")
        return self


class CollaborationRules(Preferences):
    revision: int = Field(ge=0)
    limits_version: Literal[1]


DEFAULT_RULES = CollaborationRules(
    mode="on_demand", allow_requests=True, revision=0, limits_version=1
)


class CollaborationConflict(CapabilityError):
    code = "collaboration_conflict"

    def __init__(self):
        super().__init__(
            "本步骤要求另一位独立参与者，与单智能体办理的限制冲突，不能改为自查。"
        )


def require_separate_member(
    original: CollaborationRules | None, current: CollaborationRules
) -> None:
    """An approved graph still needs isolation, funding and review eligibility elsewhere."""
    if current.mode == "single" or original is not None and original.mode == "single":
        raise CollaborationConflict()
