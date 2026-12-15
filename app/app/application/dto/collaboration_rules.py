"""Caller contract for the owner's Collaboration settings tab."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.workbench.collaboration_rules import (
    CollaborationRules,
    Mode,
    Preferences,
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Limits(Strict):
    version: Literal[1] = 1
    modes: tuple[Mode, ...] = ("on_demand", "single")
    named_targets: Literal[False] = False
    default_only: Literal[True] = True
    external: Literal["closed"] = "closed"
    delegation_depth: Literal[0] = 0
    parallel_agents: Literal[1] = 1
    automatic_reassignment: Literal[False] = False
    sharing: Literal["step_required"] = "step_required"
    budget: Literal["original_work"] = "original_work"
    unknown_result: Literal["lookup"] = "lookup"


class Proposal(Strict):
    expected_revision: int = Field(strict=True, ge=0, le=2**63 - 2)
    limits_version: int = Field(strict=True, gt=0)
    preferences: Preferences


class Save(Proposal):
    operation_id: UUID


class Settings(Strict):
    current: CollaborationRules
    limits: Limits
    saved: CollaborationRules | None = None


class Check(Settings):
    issues: list[
        Literal[
            "revision_changed",
            "platform_changed",
            "requests_unavailable",
            "separate_member_blocked",
        ]
    ]
