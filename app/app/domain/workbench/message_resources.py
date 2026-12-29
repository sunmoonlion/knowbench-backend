"""A message narrows one revision of the user's conversation selection."""

from __future__ import annotations

from typing import Annotated, Any, Literal, Self

from pydantic import Field, model_validator

from app.domain.workbench.capabilities import Strict, digest
from app.domain.workbench.errors import StaleStateVersion

type Record = dict[str, Any]
type Reference = Annotated[str, Field(min_length=1, max_length=96)]


class MessageResources(Strict):
    mode: Literal["session", "only", "none"]
    revision: int | None = Field(default=None, strict=True, ge=0)
    refs: tuple[Reference, ...] = Field(default=(), max_length=290)

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if self.mode == "none" and self.revision is not None:
            raise ValueError("Empty scope has no session dependency")
        if (self.mode == "only") != bool(self.refs) or len(set(self.refs)) != len(
            self.refs
        ):
            raise ValueError("Select distinct references for this message only")
        for key in self.refs:
            if key.startswith("script:") and "skill:" + key[7:] not in self.refs:
                raise ValueError("A package script needs its own selected guide")
        return self

    def bind(self, selection: Record, *, first: bool = False) -> Record:
        if self.mode == "none":
            return {"mode": "none"}
        detail = selection["detail"]
        available = references(detail)
        if (
            (
                self.revision is None
                and (self.mode == "only" or (available and not first))
            )
            or (self.revision is not None and self.revision != selection["revision"])
            or not set(self.refs).issubset(available)
        ):
            raise StaleStateVersion("Review this message's resource selection")
        # Even if a row is restored at the same revision, do not silently accept
        # another account, descriptor, skill edition, entry point or purpose.
        return {
            "mode": self.mode,
            "revision": selection["revision"],
            "refs": sorted(self.refs),
            "selection_digest": digest(detail),
            "count": len(self.refs)
            if self.mode == "only"
            else len(available) - len(detail.get("skills", ())),
        }


def references(detail: Record) -> set[str]:
    return set(detail.get("tools", ())).union(
        ("skill:" + key for key in detail.get("skills", ())),
        ("script:" + key for key in detail.get("skills", ())),
        ("program:" + item["source_id"] for item in detail.get("programs", ())),
        ("method:" + item["method_id"] for item in detail.get("formal_methods", ())),
    )


def check_binding(binding: Record, selection: Record) -> None:
    if binding == {"mode": "none"}:
        return
    choice = MessageResources.model_validate(
        {k: v for k, v in binding.items() if k not in ("selection_digest", "count")}
    )
    if binding != choice.bind(selection):
        raise StaleStateVersion("Message resource selection changed before dispatch")


def narrow(binding: Record, selected: Record) -> Record:
    """Apply the selection before any program or method eligibility lookup."""
    check_binding(binding, selected)
    if binding["mode"] == "session":
        return selected
    detail = selected["detail"]
    chosen = set(binding.get("refs", ()))
    return {
        **selected,
        "detail": {
            **detail,
            "tools": [key for key in detail.get("tools", ()) if key in chosen],
            "skills": [
                key for key in detail.get("skills", ()) if "skill:" + key in chosen
            ],
            "programs": [
                item
                for item in detail.get("programs", ())
                if "program:" + item["source_id"] in chosen
            ],
            "formal_methods": [
                item
                for item in detail.get("formal_methods", ())
                if "method:" + item["method_id"] in chosen
            ],
            "skill_mode": "explicit",
            "purpose": detail.get("purpose", "") if chosen else "",
            "default_issues": [],
        },
    }
