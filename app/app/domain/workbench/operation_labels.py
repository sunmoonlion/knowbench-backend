"""Display metadata is scoped to one native definition, never part of the tool."""

from typing import Literal
from uuid import UUID

from pydantic import ConfigDict, Field, field_validator

from app.domain.workbench.capabilities import Strict


class Wording(Strict):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=100)
    purpose: str = Field(max_length=280)
    category: str = Field(max_length=80)

    @field_validator("title", "purpose", "category")
    @classmethod
    def single_line(cls, value: str):
        if value and not value.isprintable():
            raise ValueError("Use a single line of visible text")
        return value


class Label(Strict):
    audience: Literal["public", "personal"]
    revision: int = Field(strict=True, ge=0)
    source: Literal["native", "reviewer", "owner", "model"]
    wording: Wording | None


class Correction(Strict):
    operation_id: UUID
    name: str = Field(min_length=1, max_length=128)
    descriptor_digest: str = Field(pattern="^[a-f0-9]{64}$")
    revision: int = Field(strict=True, ge=1)
    label_revision: int = Field(strict=True, ge=0)
    wording: Wording


class PublicCorrection(Correction):
    basis: str = Field(pattern="^[a-f0-9]{64}$")
