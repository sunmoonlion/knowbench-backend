"""One explicit matching cap. A preference is never a confirmed amount."""

from decimal import Decimal
from typing import Literal

from pydantic import Field, field_validator

from app.domain.workbench.formal_method_generated import Strict


class MatchBudget(Strict):
    currency: Literal["CNY"]
    limit: str = Field(pattern=r"^(?:0|[1-9][0-9]{0,2})(?:\.[0-9]{1,6})?$")

    @field_validator("limit")
    @classmethod
    def valid(cls, v: str) -> str:
        if not 0 < Decimal(v) <= 100:
            raise ValueError("Matching needs a positive cap up to 100 CNY")
        return v
