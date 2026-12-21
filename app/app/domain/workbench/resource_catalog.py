"""Display rights and continuation are scoped to one personal resource list."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.workbench.resource_history import Strict

Kind = Literal["mcp", "skill", "program"]
Builtin = Literal["materials", "data"]


class ResourceSearch(Strict):
    asset_id: UUID | None = None
    term: str = Field("", max_length=160)
    locale: Literal["zh-CN", "en"] = "zh-CN"
    kind: Kind | None = None
    attention: bool = Field(False, strict=True)
    page: int = Field(1, ge=1, le=2147483647, strict=True)
    limit: int = Field(20, ge=1, le=50, strict=True)
    revision: str | None = Field(None, pattern="^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def continuation(self):
        if self.page > 1 and not self.revision:
            raise ValueError("Continue from an authorized page")
        return self


class Resource(Strict):
    id: UUID | Builtin
    kind: Kind
    name: str
    purpose: str = ""
    origin: str | None = None
    account: str | None = None
    revision: int | None = None
    version: str | None = None
    program_callers: Literal["codex", "runtime", "both", "varies"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    version_count: int | None = Field(
        default=None, ge=1, exclude_if=lambda v: v is None
    )
    recommended_version: int | None = Field(
        default=None, ge=1, exclude_if=lambda v: v is None
    )
    status: Literal[
        "active",
        "disabled",
        "withdrawn",
        "deleting",
        "deleted",
        "disconnected",
        "reauth_required",
        "task",
        "missing_dependency",
        "missing_contract",
        "no_operations",
    ]
    attention: bool = False
    has_update: bool = False
    changed_at: datetime | None = None


class PersonalResourcePage(Strict):
    items: list[Resource]
    total: int
    revision: str
    checked_at: datetime
