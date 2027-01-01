"""Display rights and continuation are scoped to one personal resource list."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.classification import (
    Catalog,
    Filter,
    IndustryCode,
    Query,
    SpecialtyCode,
)
from app.domain.specialty_display import affiliation_paths
from app.domain.workbench.capabilities import Strict

Kind = Literal["mcp", "skill", "program"]
Builtin = Literal["materials", "data"]


class UnitKey(Strict):
    entry: str = Field(min_length=1, max_length=256)
    revision: int = Field(gt=0, strict=True)
    definition: str = Field(pattern="^[0-9a-f]{64}$")


class ResourceTarget(UnitKey):
    kind: Kind
    asset_id: UUID


class ResourceAffiliation(Strict):
    classification_revision: int = Field(gt=0, strict=True)
    service_industries: tuple[IndustryCode, ...]
    specialties: tuple[SpecialtyCode, ...]


class ResourceEdit(ResourceAffiliation):
    operation: UUID
    target: ResourceTarget
    expected_revision: int = Field(ge=0, strict=True)


class Paths(Strict):
    classification_revision: int
    affiliations: dict[IndustryCode, tuple[SpecialtyCode, ...]]
    paths: tuple[str, ...]


class Classification(Paths):
    revision: int


class Suggestion(Paths):
    source: Literal["name", "purpose", "input", "output", "agent_name", "agent_purpose"]


@dataclass(frozen=True)
class ResourcePlan:
    catalog: Catalog
    condition: Query | None

    def paths(self) -> dict[str, Paths | None]:
        """Require an entire published path. Never infer from a keyword or pick a homonym."""
        result: dict[str, Paths | None] = {}
        for node in self.catalog.definition.specialties:
            groups = {node.industry: [node.code]}
            (path,) = affiliation_paths(self.catalog, groups)
            # An ambiguous or inactive path must also block competing hints.
            if (
                path in result
                or not node.active
                or not self.catalog.definition.nodes[node.industry].active
            ):
                result[path] = None
            else:
                result[path] = Paths(
                    classification_revision=self.catalog.revision,
                    affiliations={node.industry: (node.code,)},
                    paths=(path,),
                )
        return result


class Assignment(Classification):
    operation: UUID


class SpecialtyReceipt(Strict):
    target: ResourceTarget
    classification: Assignment


class Unit(UnitKey):
    purpose: str
    classification: Assignment | None
    public_classification: Classification | None
    suggestion: Suggestion | None


class ResourceCriteria(Strict):
    classification: Filter | None

    @model_validator(mode="after")
    def services_only(self) -> Self:
        if self.classification and any(c.industry for c in self.classification.choices):
            raise ValueError("Resources use service industries")
        return self


class ResourceQuery(ResourceCriteria):
    classification: Filter | None = None
    term: str = Field(default="", max_length=160, pattern=r"^[^\x00]*$")
    page: int = Field(default=1, ge=1, le=2147483647, strict=True)


class CandidateSource(Strict):
    kind: Kind
    asset_id: UUID
    revision: int = Field(gt=0, strict=True)
    entry: str | None = Field(default=None, min_length=1, max_length=256)


class ResourceSearch(ResourceQuery):
    within: tuple[CandidateSource, ...] | None = Field(default=None, min_length=1)
    view: Literal["sources", "units"] = "sources"
    asset_id: UUID | None = None
    locale: Literal["zh-CN", "en"] = "zh-CN"
    kind: Kind | None = None
    attention: bool = Field(default=False, strict=True)
    limit: int = Field(default=20, ge=1, le=50, strict=True)
    revision: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def continuation(self) -> Self:
        if self.within and self.view != "units":
            raise ValueError("Only units can be narrowed to candidate revisions")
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
    suggested: bool = Field(default=False, exclude_if=lambda shown: not shown)
    unit: Unit | None = Field(default=None, exclude_if=lambda v: v is None)
    attention: bool = False
    has_update: bool = False
    changed_at: datetime | None = None


@dataclass(frozen=True)
class LicensedEntry:
    entry: str
    revision: int
    purpose: str
    basis: str
    license: str
    release: str
    evidence: dict[str, str]


@dataclass(frozen=True)
class ResourceRows:
    items: list[Resource]
    sources: int
    units: int
    skills: int
    checksum: tuple[int | None, int | None]


class PersonalResourcePage(Strict):
    items: list[Resource]
    source_count: int
    unit_count: int
    skill_count: int
    total: int
    revision: str
    checked_at: datetime
