"""The confirmed platform cap belongs to one interactive round, never to its model key."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

TurnScene = Literal["chat", "work", "expert"]


class TurnBudget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    scene: TurnScene
    currency: Literal["CNY"]
    # No amount means no authority for platform charges. It is not a report of zero cost.
    limit: str | None = Field(
        default=None, pattern=r"^(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,6})?$"
    )
