"""Personal identity management. Receipts refer to an immutable revision."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


Scene = Literal["chat", "work", "expert", "immediate"]
State = Literal["configured", "disabled", "retired"]
Action = Literal["create", "copy", "edit", "disable", "restore", "retire"]


class Profile(Strict):
    name: str = Field(min_length=1, max_length=80)
    duty: str = Field(min_length=1, max_length=2000)
    scenes: list[Scene] = Field(max_length=4, default_factory=lambda: ["chat", "work"])

    @field_validator("scenes")
    @classmethod
    def manual_selection(cls, value: list[Scene]) -> list[Scene]:
        if len(set(value)) != len(value):
            raise ValueError("duplicate scene")
        return sorted(value)

    @field_validator("name", "duty")
    @classmethod
    def plain_text(cls, value: str) -> str:
        if any(ord(c) < 32 and c not in "\r\n\t" for c in value):
            raise ValueError("invalid text")
        return value


class Change(Strict):
    action: Action
    operation_id: UUID
    expected_revision: int = Field(strict=True, ge=0, le=2**63 - 2)
    agent_id: UUID | None = None
    profile: Profile | None = None

    @model_validator(mode="after")
    def valid_action(self):
        if self.action == "create":
            if self.agent_id is not None or self.expected_revision != 0:
                raise ValueError("new identity required")
        elif self.agent_id is None or not self.expected_revision:
            raise ValueError("original identity and revision required")
        if (self.profile is not None) != (self.action in {"create", "edit"}):
            raise ValueError("profile does not match action")
        return self


class Reference(Strict):
    agent_id: UUID
    revision: int


class PersonalAgent(Reference):
    profile: Profile
    created_at: datetime
    updated_at: datetime
    state: State
    generation: int
    actions: list[Action]
    execution: Literal["not_open"] = "not_open"
    # No personal participant, plan bindings or execution history in this release.
    last_used_at: None = None
    linked_plans: Literal[0] = 0


class PageCursor(Strict):
    at: datetime
    after: UUID


class Directory(Strict):
    items: list[PersonalAgent]
    next: PageCursor | None


class Receipt(Strict):
    operation_id: UUID
    action: Action
    saved: Reference
    current: PersonalAgent
