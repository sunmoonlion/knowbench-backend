"""Local admission limits for tool declarations. They never increase paid limits."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from pydantic import Field, model_validator

from app.domain.workbench.capabilities import Strict

SEARCH = "search_turn_resources"
PAGE_SIZE = 5
MAX_SEARCHES = 8
PAGE_BYTES = 4096


class ResourceWindow(Strict):
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    context_tokens: int = Field(strict=True, gt=0)
    # Host instructions, built-ins, answer, tool returns and safety margin.
    reserved_tokens: int = Field(strict=True, gt=0)
    declaration_bytes: int = Field(strict=True, gt=0, le=262144)
    entries: int = Field(strict=True, gt=0, le=200)

    @model_validator(mode="after")
    def allows_input(self):
        if self.reserved_tokens >= self.context_tokens:
            raise ValueError("The model route leaves no input allowance")
        return self


class PageRequest(Strict):
    query: str = Field(default="", max_length=96)
    cursor: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


def wire_bytes(value: object) -> int:
    return len(
        json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
    )


@dataclass(frozen=True, slots=True)
class Prompt:
    provider: str
    model: str
    input_bytes: int


@dataclass(frozen=True, slots=True)
class Allowance:
    entries: int = 16
    declaration_bytes: int = 16384
    basis: str = "local_limit"

    @classmethod
    def calculate(
        cls,
        windows: tuple[ResourceWindow, ...],
        prompt: Prompt | None,
        report: dict[str, Any] | None,
    ) -> Allowance:
        if prompt is None:
            return cls()
        rule = next(
            (
                v
                for v in windows
                if (v.provider, v.model) == (prompt.provider, prompt.model)
            ),
            None,
        )
        # The previous request already includes its history. Never sum cumulative
        # token counters or use a previous model to increase the route allowance.
        report = report or {}
        last = report.get("last")
        occupied = last.get("totalTokens") if isinstance(last, dict) else None
        observed = report.get("modelContextWindow")
        cap = rule.declaration_bytes if rule else cls().declaration_bytes
        if (
            type(observed) is int
            and type(occupied) is int
            and observed > 0
            and occupied >= 0
        ):
            limit = min(rule.context_tokens, observed) if rule else observed
            used = occupied
        elif rule:
            limit = rule.context_tokens
            used = 0
        else:
            return cls()
        reserved = rule.reserved_tokens if rule else 32768
        remaining = limit - reserved - used - prompt.input_bytes
        # Estimated upper bound for byte-based tokenizers on new material.
        return cls(
            rule.entries if rule else cls().entries,
            max(0, min(cap, remaining)),
            "route_estimate" if rule else "observed_estimate",
        )
