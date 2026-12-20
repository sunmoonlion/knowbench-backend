"""Task authority is decided at the original step, independently of turn approvals."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from app.domain.workbench.capabilities import Strict
from app.domain.workbench.method_capabilities import AccessRequirement
from app.domain.workbench.resource_delegation import (
    DelegationOption,
    ResourceAuthorityRef,
)
from app.domain.workbench.skill_dependencies import SkillDependency

Key = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Action = Literal["grant", "refuse", "reconsider", "withdraw"]
Status = Literal[
    "required", "active", "expired", "withdrawn", "refused", "unavailable", "unverified"
]


class ResourceChoice(Strict):
    tools: list[str] = Field(default_factory=list, max_length=30)
    skills: list[str] = Field(default_factory=list, max_length=10)
    delegations: dict[str, ResourceAuthorityRef] = Field(
        default_factory=dict, max_length=30
    )

    @model_validator(mode="after")
    def check(self):
        if not self.delegations.keys() <= set(self.tools):
            raise ValueError("Delegation must name a selected tool")
        if len(set(self.tools)) != len(self.tools) or len(set(self.skills)) != len(
            self.skills
        ):
            raise ValueError("Duplicate binding")
        return self


class ResourceDecision(Strict):
    operation_id: UUID
    request_id: Key
    revision: Key
    action: Action
    contexts: tuple[Key, ...] = Field(min_length=1, max_length=100)
    choice: ResourceChoice | None = None
    expires_at: AwareDatetime | None = None
    previous: UUID | None = None

    @model_validator(mode="after")
    def check(self):
        if len(set(self.contexts)) != len(self.contexts):
            raise ValueError("Duplicate steps")
        if (self.action == "reconsider") != (self.previous is not None):
            raise ValueError("Only reconsideration names the original refusal")
        if self.action in ("refuse", "withdraw") and (
            self.choice is not None or self.expires_at is not None
        ):
            raise ValueError("Only a grant may include resource choices")
        return self


class ResourceOption(Strict):
    key: str
    kind: Literal["tool", "skill"]
    name: str
    account: str
    revision: int
    available: bool
    requirement_id: str | None
    dependencies: list[SkillDependency] = Field(
        default_factory=list, exclude_if=lambda v: not v
    )


class ResourcePath(Strict):
    context: Key
    step_id: str
    title: str
    index: int
    delivery: list[str]
    depends_on: list[str]
    current: bool
    completed: bool
    status: Status
    last_decision: UUID | None
    expires_at: AwareDatetime | None
    selected: ResourceChoice | None
    actions: list[Action]
    delegation_options: list[DelegationOption]
    calls: dict[str, int]


class ResourceRequest(Strict):
    request_id: Key
    revision: Key
    requirements: list[AccessRequirement]
    options: list[ResourceOption]
    suggested: ResourceChoice | None
    skills: dict[str, str]
    paths: list[ResourcePath]
    deadline: AwareDatetime
    waiting: bool
    fixed: bool


class ResourceReceipt(Strict):
    operation_id: UUID
    task_id: UUID
    request_id: Key
    revision: int
    action: Action
    previous: UUID | None
    decided_at: AwareDatetime
    expires_at: AwareDatetime | None
    steps: dict[str, str]
    deadlines: dict[str, AwareDatetime]
    authorized: dict[str, list[str]]
    outstanding: list[str]
    resumed: bool
    paused: bool


class ResourcePage(Strict):
    task_id: UUID
    requests: list[ResourceRequest]
    history: list[ResourceReceipt]
    completed: list[str]
    paused: bool
    closed: bool
    spent: str
    currency: str
    checked_at: AwareDatetime
