"""Draft platform references only. No switches, authority, prompts or credentials."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


Action = Literal["create", "edit", "copy"]


class Assignment(Strict):
    assignment_id: UUID
    app: str
    business_id: UUID
    business_name: str
    responsible: UUID
    valid_until: datetime


class Profile(Strict):
    name: str = Field(min_length=1, max_length=80)
    duty: str = Field(default="", max_length=500)
    matters: str = Field(default="", max_length=500)
    prohibited: str = Field(default="", max_length=500)
    delivery: str = Field(default="", max_length=200)
    budget_reference: str = Field(default="", max_length=120)

    @field_validator("*")
    @classmethod
    def plain_text(cls, value: str) -> str:
        if any(ord(c) < 32 and c not in "\r\n\t" for c in value):
            raise ValueError("invalid characters")
        return value


class Change(Strict):
    assignment_id: UUID
    operation_id: UUID
    action: Action
    agent_id: UUID | None = None
    expected_revision: int = Field(ge=0, lt=2**63, strict=True)
    profile: Profile | None = None

    @model_validator(mode="after")
    def validate_reference(self):
        new = self.action == "create"
        if new != (self.agent_id is None) or new != (self.expected_revision == 0):
            raise ValueError("missing or unexpected original reference")
        if (self.action == "copy") != (self.profile is None):
            raise ValueError("profile required only for create and edit")
        return self


class Reference(Strict):
    agent_id: UUID
    revision: int


class Item(Reference):
    assignment_id: UUID
    name: str
    saved_at: datetime
    state: Literal["draft"] = "draft"
    execution: Literal["not_open"] = "not_open"


class Cursor(Strict):
    at: datetime
    after: UUID


class Directory(Strict):
    assignments: list[Assignment]
    items: list[Item]
    next: Cursor | None


class Detail(Item):
    profile: Profile
    action: Action
    missing: list[str]
    entry_points: tuple[()] = ()
    actions: tuple[Literal["edit"], Literal["copy"]] = ("edit", "copy")
    # No responsibility-app plan connection or budget validation at registration.
    plan_check: Literal["unverified"] = "unverified"
    budget_check: Literal["unverified"] = "unverified"


class Receipt(Strict):
    operation_id: UUID
    action: Action
    saved: Reference
    current: Detail
