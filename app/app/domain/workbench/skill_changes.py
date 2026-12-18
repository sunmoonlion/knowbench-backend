"""One installation decision. Its preview never conveys a right to execute."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import UUID4, Field

from app.domain.workbench.capabilities import Strict
from app.domain.workbench.skill_installation import SkillPin

Action = Literal["enable", "disable", "remove", "switch", "follow", "unfollow"]


class SkillSession(Strict):
    session_id: UUID
    title: str | None
    asset_id: UUID
    version: str
    mode: Literal["auto", "explicit"]


class SkillBinding(Strict):
    method_id: UUID
    title: str | None
    method_version: int
    asset_id: UUID
    version: str


class SkillUse(Strict):
    task_id: UUID | None
    session_id: UUID
    call_id: UUID | None
    step: str | None
    status: str
    asset_id: UUID
    version: str


class SkillImpact(Strict):
    pin: SkillPin
    target: UUID4
    action: Action
    sessions: list[SkillSession]
    methods: list[SkillBinding]
    uses: list[SkillUse]
    basis: str


class SkillChange(Strict):
    pin: SkillPin
    operation_id: UUID4
    action: Action
    target: UUID4
    basis: str = Field(pattern=r"^[a-f0-9]{64}$")


class SkillReceipt(Strict):
    operation_id: UUID
    action: Action
    installation_id: UUID
    revision: int
    previous_id: UUID
    asset_id: UUID
    changed_at: datetime
    uses: list[SkillUse]
    current_uses: list[SkillUse]
