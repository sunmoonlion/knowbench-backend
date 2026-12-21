"""Portable step requirements, without account credentials or installation IDs."""

from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    model_validator,
)


class Requirement(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class McpRequirement(Requirement):
    url: str = Field(min_length=8, max_length=1000)
    name: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def endpoint(self):
        parts = urlsplit(self.url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
        ):
            raise ValueError(
                "MCP requirement must name an HTTPS endpoint without credentials"
            )
        return self


class SkillRequirement(Requirement):
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    version: str = Field(min_length=1, max_length=50)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    required_tools: tuple[McpRequirement, ...] = Field(
        default=(), max_length=30, exclude_if=lambda value: not value
    )


Name = Annotated[str, Field(strict=True, min_length=1, max_length=128)]


class ResourceScope(Requirement):
    resource_kind: Literal["connector"] = "connector"
    resource_role: Name
    values: tuple[
        Annotated[str, Field(strict=True, min_length=1, max_length=2048)], ...
    ] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.values)) != len(self.values):
            raise ValueError("Duplicate permitted resource")
        return self


class DataTransfer(Requirement):
    destination: str = Field(min_length=8, max_length=1000)
    argument_fields: tuple[Name, ...] = Field(max_length=100)
    purpose: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def valid(self):
        McpRequirement(url=self.destination, name="transfer")
        if len(set(self.argument_fields)) != len(self.argument_fields):
            raise ValueError("Duplicate outbound argument field")
        if not self.purpose.strip():
            raise ValueError("Data transfer purpose must not be blank")
        return self


class AccessRequirement(Requirement):
    """Business permission, independent of installation IDs and tool names.

    First supported scope: connector operations with exact resource sets and
    top-level outbound argument fields. Unsupported expressions are rejected.
    This declaration is a ceiling, not authorization by the account owner.
    """

    requirement_id: Name
    capability_ref: Name
    version: Name
    operations: tuple[Name, ...] = Field(min_length=1, max_length=30)
    resources: tuple[ResourceScope, ...] = Field(max_length=30)
    data_transfer: DataTransfer
    required_when: Literal["always", "when_selected"] = "always"
    on_unavailable: Literal["pause", "fail", "skip_optional"] = "pause"
    origin_steps: tuple[Name, ...] = Field(
        default=(), max_length=100, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.operations)) != len(self.operations):
            raise ValueError("Duplicate permitted operation")
        roles = [(r.resource_kind, r.resource_role) for r in self.resources]
        if len(set(roles)) != len(roles):
            raise ValueError("Duplicate resource scope")
        return self


class ProgramPin(Requirement):
    """Exact center program identity shared by authoring and Skill dependencies."""

    source_id: UUID
    version: int = Field(strict=True, ge=1, le=2147483647)
    digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    contract_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")


ProgramCaller = Literal["runtime", "codex"]


def verify_program_caller(limit: ProgramCaller | None, *, extraction: bool):
    """The author selects a recipe in the workshop. A version can narrow it."""
    if limit is not None and limit != ("codex" if extraction else "runtime"):
        raise ValueError("This program version does not support the selected caller")


def program_entry_key(entry: dict, *, multiple: bool) -> str:
    """The file identifies a single entry. Multiple launch modes need distinct keys."""
    if not multiple:
        return entry["path"]
    return "function:" + entry["name"] if entry["kind"] == "function" else entry["kind"]


class ProgramSelection(ProgramPin):
    entry: str = Field(min_length=1, max_length=200)


class ProgramInterface(ProgramSelection):
    """One visible version for the authoring picker. No code or launch command."""

    caller_limit: ProgramCaller | None
    name: str = Field(min_length=1, max_length=200)
    purpose: str = Field(min_length=1, max_length=1000)
    kind: Literal["script_file", "cli", "function"]
    python: str = Field(min_length=1, max_length=32)
    dependencies: tuple[str, ...]
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    program_access: AccessRequirement | None

    @model_validator(mode="after")
    def closed_interfaces(self):
        for schema in (self.input_schema, self.output_schema):
            if (
                schema.get("type") != "object"
                or schema.get("additionalProperties") is not False
            ):
                raise ValueError("Expected a closed program interface")
        return self


TrialState = Literal[
    "queued", "running", "stopping", "stopped", "succeeded", "failed", "unknown"
]
TrialComparison = Literal["none", "pending", "matched", "different", "unavailable"]


class SampleQuery(Requirement):
    """Read two independently selected pages of this author's registered trials."""

    source_id: UUID
    version: int = Field(ge=1, le=2147483647)
    digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    baseline_version: int = Field(ge=1, le=2147483647)
    baseline_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    older_baseline: UUID | None = None
    older_candidate: UUID | None = None

    @model_validator(mode="after")
    def distinct(self):
        if self.version == self.baseline_version:
            raise ValueError("Choose two different versions")
        return self


class SampleEvidence(Requirement):
    entry_key: str | None = Field(
        default=None,
        pattern=r"^(?:script_file|cli|function:[A-Za-z][A-Za-z0-9_]{0,99})$",
        exclude_if=lambda v: v is None,
    )
    trial_id: UUID
    created_at: AwareDatetime
    state: TrialState
    comparison: TrialComparison
    has_older: StrictBool


class SampleComparison(Requirement):
    """No trial arguments, original files, model text or actual values cross sites."""

    query: SampleQuery
    baseline: SampleEvidence | None
    candidate: SampleEvidence | None
    same_inputs: StrictBool | None
    same_environment: StrictBool | None
    same_expectations: StrictBool | None
    same_outputs: StrictBool | None

    @model_validator(mode="after")
    def verified_pair(self):
        a, b = self.baseline, self.candidate
        if (
            (a and a.trial_id == self.query.older_baseline)
            or (b and b.trial_id == self.query.older_candidate)
            or (a and b and a.trial_id == b.trial_id)
        ):
            raise ValueError("Invalid comparison page")
        if self.same_inputs is not None and not (
            a and b and a.state == b.state == "succeeded"
        ):
            raise ValueError("Missing successful trials")
        if (self.same_inputs is True) != (self.same_outputs is not None):
            raise ValueError("Only compare outputs for the same input")
        if self.same_expectations is not None and (
            self.same_inputs is not True
            or not a
            or not b
            or a.comparison not in ("matched", "different")
            or b.comparison not in ("matched", "different")
        ):
            raise ValueError("Unverified expectations")
        if (self.same_inputs is None) != (self.same_environment is None):
            raise ValueError("Unverified environment")
        return self


class MethodToolBinding(McpRequirement):
    requirement_id: Name


class MethodCapabilities(Requirement):
    tools: tuple[MethodToolBinding, ...] = Field(default=(), max_length=30)
    skills: tuple[SkillRequirement, ...] = Field(default=(), max_length=10)

    @property
    def operations(self) -> frozenset[tuple[str, str]]:
        return frozenset((t.url, t.name) for t in self.tools)

    @model_validator(mode="after")
    def unique(self):
        if len(self.operations) != len(self.tools):
            raise ValueError("duplicate MCP requirement")
        if len({s.name for s in self.skills}) != len(self.skills):
            raise ValueError("duplicate Skill requirement")
        declared = self.operations
        if any(
            (t.url, t.name) not in declared
            for s in self.skills
            for t in s.required_tools
        ):
            raise ValueError(
                "Skill dependencies must be declared in the method tool scope"
            )
        return self


class MethodAccess(Requirement):
    access_requirements: tuple[AccessRequirement, ...] = Field(
        default=(), max_length=30, exclude_if=lambda value: not value
    )
    managed_capabilities: MethodCapabilities | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def bound_permissions(self):
        ids = [r.requirement_id for r in self.access_requirements]
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate access requirement ID")
        refs = (
            {t.requirement_id for t in self.managed_capabilities.tools}
            if self.managed_capabilities
            else set()
        )
        if refs != set(ids):
            raise ValueError(
                "Every tool binding must reference a declared access requirement; "
                "unused requirements are forbidden"
            )
        return self


def matches_tool(requirements: MethodCapabilities, asset: dict, tool: dict) -> bool:
    return any(
        r.url == asset["detail"]["url"] and r.name == tool["name"]
        for r in requirements.tools
    )


def matches_skill(requirements: MethodCapabilities, asset: dict) -> bool:
    """An optional use outside this step cannot supply a tool or block the Skill."""
    needs = asset["detail"].get("tool_requirements", [])
    declared = {(t["url"], t["name"]) for t in needs}
    # Without a stated condition we cannot separate the need from the whole Skill.
    unconditional = {(t["url"], t["name"]) for t in needs if not t.get("purpose")}
    if not unconditional <= requirements.operations:
        return False
    return any(
        r.name == asset["name"]
        and r.version == asset["detail"]["version"]
        and r.digest == asset["detail"]["digest"]
        and {(t.url, t.name) for t in r.required_tools} <= declared
        and (
            not r.required_tools
            or unconditional <= {(t.url, t.name) for t in r.required_tools}
        )
        for r in requirements.skills
    )
