"""Provider-owned v1 response contracts for managed capabilities."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from app.domain.workbench.capabilities import PairedTarget, Strict
from app.domain.workbench.connection_changes import ConnectionReceipt
from app.domain.workbench.connection_oauth import AuthorizationTerms
from app.domain.workbench.conversation_programs import ReviewedPick
from app.domain.workbench.formal_method_admission_generated import FormalMethodSource
from app.domain.workbench.formal_method_execution_generated import ProgramFile
from app.domain.workbench.formal_method_generated import (
    FileManifestFields,
    ManifestLabels,
    MethodRef,
)
from app.domain.workbench.link_operations import LocalEvent, Reason, Status
from app.domain.workbench.mcp_refresh import (
    AffectedSession,
    RefreshReceipt,
    RefreshStatus,
)
from app.domain.workbench.mcp_reviews import ReviewOption
from app.domain.workbench.method_capabilities import (
    AccessRequirement,
    MethodCapabilities,
)
from app.domain.workbench.operation_labels import Label
from app.domain.workbench.platform_skills import PlatformOffer, PlatformPin
from app.domain.workbench.program_drafts import ProgramSource
from app.domain.workbench.resource_catalog import Assignment, Unit
from app.domain.workbench.resource_delegation import (
    DelegationOption,
    ResourceAuthorityRef,
)
from app.domain.workbench.skill_dependencies import EditionRequirement, SkillDependency
from app.domain.workbench.skill_installation import SkillFile, SkillHistory, SkillSource
from app.domain.workbench.skill_programs import (
    EditionProgram,
    ProgramEvidence,
    ProgramMatch,
)


class Tool(Strict):
    name: str
    description: str
    inputSchema: dict[str, Any]
    outputSchema: dict[str, Any] | None = None


class RegisteredTool(Tool):
    key: str


class OAuthAccount(Strict):
    provider_id: str
    protocol: Literal["mcp", "a2a"]
    issuer: str
    account_id: str
    scopes: list[str]


class ConnectionDetail(Strict):
    paired: PairedTarget | None = None
    service_id: UUID | None = None
    service_revision: int | None = None
    service_unavailable: bool = False
    url: str
    account_label: str
    auth: Literal["none", "bearer", "oauth"]
    oauth: OAuthAccount | None = None
    bearer_verified: bool = False
    reauth_reason: str | None = None
    tools: list[RegisteredTool]
    checked_at: str
    revocation: str | None = None


class InstalledRequirement(EditionRequirement):
    connection_id: UUID | None = None


class SkillDetail(Strict):
    platform: PlatformPin | None = None
    source: SkillSource | None = None
    display_name: str | None = None
    imported_from: (
        Literal["repository", "markdown", "written", "zip", "platform"] | None
    ) = None
    description: str
    version: str
    digest: str
    tool_requirements: list[InstalledRequirement] = Field(default_factory=list)
    program_requirements: list[EditionProgram] = Field(
        default_factory=list, exclude_if=lambda v: not v
    )
    program_status: list[ProgramMatch] = Field(
        default_factory=list, exclude_if=lambda v: not v
    )
    dependency_status: list[SkillDependency] = Field(default_factory=list)
    format: Literal["instruction-markdown", "skill-package-zip"]
    files: list[SkillFile] = Field(default_factory=list)


class Asset(Strict):
    id: UUID
    kind: Literal["connection", "skill"]
    name: str
    revision: int
    status: Literal["active", "disabled", "disconnected", "reauth_required"]
    detail: ConnectionDetail | SkillDetail
    created_at: datetime
    updated_at: datetime


class SkillImportResult(Asset):
    operation_id: UUID
    classification: Assignment | None


class AccountLink(Strict):
    id: UUID
    name: str
    account_label: str


class PublicListing(Strict):
    status: Literal["complete", "login"]
    checked_at: datetime
    count: int | None
    digest: str | None = Field(pattern=r"^[a-f0-9]{64}$")


class BrowserScope(Strict):
    location: Literal["cloud_browser"]
    site: str
    result_path: str
    input_label: str
    result_label: str
    sends: str
    returns: str
    format: Literal["date", "decimal"] | FileManifestFields
    driver: Literal["@playwright/mcp"]
    version: str
    browser: str


class LocalScope(Strict):
    location: Literal["local_browser", "local_desktop"]
    source: str
    application_version: str | None
    heading: str
    input_label: str
    submit_label: str
    result_label: str
    sends: str
    returns: str
    format: Literal["date", "decimal"] | ManifestLabels
    driver: Literal["cua-driver"]
    version: str


class BrowserStep(Strict):
    generation: int
    step: int
    event: Literal[
        "claimed",
        "navigate",
        "request",
        "response",
        "type",
        "submit",
        "verify",
        "verified",
    ]
    proof: str | None
    recorded_at: datetime


class ReviewedOperation(Strict):
    agent_approved: bool
    direct_approved: bool
    browser: BrowserScope | None = None
    local: LocalScope | None = None
    operation: str
    version: str
    effect: Literal["read", "write", "send"]


class PublicOperation(Tool):
    label: Label | None = None
    descriptor_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    reviewed: ReviewedOperation | None


class PublicOperations(Strict):
    service_id: UUID
    revision: int
    listing: PublicListing
    total: int
    offset: int
    approved_count: int
    agent_count: int
    direct_count: int
    items: list[PublicOperation]


class AdminOperation(PublicOperation):
    proposal: ReviewOption | None


class AdminOperations(PublicOperations):
    items: list[AdminOperation]


class Service(Strict):
    locations: list[Literal["cloud_browser", "local_browser", "local_desktop"]] = Field(
        default_factory=list
    )
    public_listing: PublicListing | None
    authorization: AuthorizationTerms | None
    service_id: UUID
    revision: int
    name: str
    provider: str
    purpose: str
    authentication: list[Literal["none", "bearer", "oauth"]]
    protocol: Literal["mcp"]
    verifies_bearer: bool
    accounts: list[AccountLink]


class OperationResourceField(Strict):
    role: str
    path: list[str]


class OperationTerms(Strict):
    resource_fields: list[OperationResourceField]
    attachment_field: str | None
    browser: BrowserScope | None = None
    local: LocalScope | None = None
    descriptor_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class DependencyOption(OperationTerms):
    effect: Literal["read", "write", "send"]
    argument_fields: list[str]
    open_arguments: bool
    url: str
    name: str
    service: str


class OperationReview(OperationTerms):
    agent_approved: bool
    direct_approved: bool
    label: Label | None = None
    operation_version: str | None
    verified_zero_cost: bool
    effect: Literal["read", "write", "send"] | None
    eligibility: Literal["active", "inactive", "unverified", "held"]


class OperationEvidence(OperationReview):
    has_wording_turn: bool = False


class InstallationView(Strict):
    units: dict[str, Unit]
    published_count: int | None = None
    platform_offers: list[PlatformOffer] = Field(default_factory=list)
    history: SkillHistory | None = None
    authorization: AuthorizationTerms | None
    refresh: RefreshReceipt | None = None
    connection_change: ConnectionReceipt | None = None
    affected_sessions: list[AffectedSession] = Field(default_factory=list)
    operation_evidence: dict[str, OperationEvidence]
    asset: Asset | None
    services: list[Service]
    next_service: UUID | None = None
    requirements: list[DependencyOption]
    runtime_enabled: bool
    script_execution_enabled: bool


class AvailableTool(RegisteredTool, OperationReview):
    selection_proof: str | None = Field(pattern=r"^[a-f0-9]{64}$")


class OperationAccount(Strict):
    connection_id: UUID
    revision: int
    connection_name: str
    account_label: str
    url: str
    paired: PairedTarget | None
    listing: RefreshStatus | None
    tools: list[AvailableTool]


class Issue(Strict):
    ref: str
    code: str


class MethodContext(Strict):
    task_id: UUID
    profile_id: str
    step_id: str | None
    declared_tools: list[str]
    managed_bindings_supported: bool
    context: str | None = None
    requirements: MethodCapabilities | None = None
    access_requirements: list[AccessRequirement] = Field(default_factory=list)
    permission_status: Literal[
        "not_required", "unconfirmed", "active", "revoked", "expired"
    ]
    delegation_options: list[DelegationOption] = Field(default_factory=list)


class TurnOperation(Strict):
    connection_id: UUID
    revision: int
    name: str
    state: Literal["available", "closed", "blocked", "missing", "unverified"]
    records: int | None = Field(ge=0)
    latest: UUID | None


class ResourceLoad(Strict):
    candidates: int = Field(ge=0)
    declarations: int = Field(ge=0)
    declaration_bytes: int = Field(ge=0)
    search_only: bool
    searches: int = Field(ge=0)


class TurnOperations(Strict):
    turn_id: str
    load: ResourceLoad | None
    operations: list[TurnOperation]


class Selection(Strict):
    programs: list[ReviewedPick] = Field(max_length=20)
    session_id: UUID
    method: MethodContext | None
    revision: int
    tools: list[str]
    skills: list[str]
    formal_methods: tuple[MethodRef, ...] = Field(default=(), max_length=20)
    delegations: dict[str, ResourceAuthorityRef] = Field(default_factory=dict)
    skill_mode: Literal["auto", "explicit"]
    skill_revisions: dict[str, int]
    purpose: str
    editable: bool
    prepared_revision: int | None
    turn: TurnOperations | None
    preparation: str
    issues: list[Issue]
    tool_limit: int = Field(gt=0)
    script_skills: list[UUID]
    operation_accounts: list[OperationAccount]
    available_skills: list[Asset]


class AttachmentPreview(Strict):
    name: str
    size: int
    sha256: str


class ApprovalResource(Strict):
    resource_kind: str
    resource_role: str
    values: list[str]


class ConnectorApproval(Strict):
    paired: PairedTarget | None = None
    browser: BrowserScope | None = None
    local: LocalScope | None = None
    verified_zero_cost: bool
    operation: str
    effect: Literal["read", "write", "send"]
    destination: str
    arguments_digest: str
    resources: list[ApprovalResource]
    attachments: list[AttachmentPreview]
    read_until: datetime | None
    origin: UUID | None
    granted: bool
    revoked: bool


class CommonCallDetail(Strict):
    approval: ConnectorApproval | None = None
    connection_id: UUID | None
    revision: int
    connection_name: str
    account_label: str
    purpose: str
    tool: Tool
    arguments: dict[str, Any]
    approval_token: str = Field(repr=False)
    result: Any = None


class ViewOrigin(Strict):
    call_id: UUID
    entry_changed: bool
    result_label: str = Field(min_length=1, max_length=120)
    verified_at: AwareDatetime
    valid_until: AwareDatetime

    @model_validator(mode="after")
    def time_order(self):
        if self.verified_at >= self.valid_until:
            raise ValueError("The observation must precede its deadline")
        return self


class CallDetail(CommonCallDetail):
    view_origin: ViewOrigin | None = Field(default=None, exclude_if=lambda v: v is None)
    source_asset_id: UUID | None = None
    execution_kind: Literal["skill_script"] | None = None
    selection_revision: int
    runtime: str
    method: dict[str, str] | None = None


class HostCallDetail(CommonCallDetail):
    execution_kind: Literal["formal_mcp", "formal_a2a"]
    source_asset_id: UUID
    connection_id: UUID


class FormalFunctionDetail(CommonCallDetail):
    material_sha256: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda v: v is None
    )
    execution_kind: Literal["formal_function"]
    source_asset_id: None
    connection_id: None
    registered_source: FormalMethodSource


class FormalScriptDetail(CommonCallDetail):
    execution_kind: Literal["formal_script"]
    source_asset_id: UUID
    connection_id: None
    script_quote: dict[str, Any]


class DirectScriptDetail(FormalScriptDetail):
    program_files: list[ProgramFile] = Field(
        default_factory=list, max_length=7, exclude_if=lambda value: not value
    )
    source_asset_id: None
    registered_source: FormalMethodSource


class InstructionQuote(Strict):
    provider: str
    model: str
    destination: str
    currency: str
    maximum: str


class FormalInstructionDetail(CommonCallDetail):
    execution_kind: Literal["formal_instruction"]
    source_asset_id: UUID
    connection_id: None
    instruction_quote: InstructionQuote


class DirectInstructionDetail(FormalInstructionDetail):
    source_asset_id: None
    registered_source: FormalMethodSource


class TurnProgramReview(Strict):
    skill: ProgramEvidence | None = Field(default=None, exclude_if=lambda v: v is None)
    destination: str
    turn_id: str
    arguments: dict[str, Any]
    approval_token: str = Field(repr=False)


class RegistryScriptDetail(Strict):
    entry_key: str | None = Field(default=None, exclude_if=lambda v: v is None)
    review: TurnProgramReview | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    result: Any = None
    execution_kind: Literal["registry_script"]
    source_asset_id: None
    connection_id: None
    script_quote: dict[str, Any]
    source: ProgramSource
    approval_digest: str


class ModelProbeCallDetail(CommonCallDetail):
    execution_kind: Literal["formal_probe"]
    source_asset_id: UUID
    connection_id: UUID
    selection_revision: int
    runtime: str


class RegisteredFunctionProbeDetail(CommonCallDetail):
    execution_kind: Literal["formal_probe"]
    source_asset_id: None
    connection_id: None
    registered_source: FormalMethodSource
    selection_revision: int
    runtime: str


class FormalModelCallDetail(CommonCallDetail):
    execution_kind: Literal["formal_method_model"]
    source_asset_id: UUID
    connection_id: UUID
    selection_revision: int
    runtime: str
    reference: MethodRef
    method_title: str


class BusinessMethodBasis(Strict):
    path: list[str]
    version: int
    revision: int
    method_scope: Literal["envelope", "per_action"]
    approved: bool | None
    decline_impact: Literal["end_execution"]


class BusinessDecision(Strict):
    method_basis: BusinessMethodBasis | None = None
    reason: (
        Literal[
            "per_action",
            "deferred",
            "platform",
            "unresolved",
            "out_of_scope",
            "revoked",
            "unverified",
        ]
        | None
    ) = None
    status: Literal["pending", "consumed", "cancelled", "expired"]
    target_state_version: int | None
    expires_at: datetime | None
    options: list[Literal["accept", "accept_read_scope", "decline"]]
    choice: Literal["accept", "accept_read_scope", "decline"] | None
    answer_id: UUID | None
    decided_at: datetime | None


class LocalProgress(Strict):
    generation: int
    expires: int
    revision: int
    status: Status | Literal["submitted"]
    reason: Reason
    events: list[LocalEvent]
    control: Literal["run", "pause", "stop"]
    control_revision: int
    recorded_at: datetime


class Call(Strict):
    queue_control: Literal["cancel_wait", "task"] | None = None
    local_progress: LocalProgress | None = None
    browser_steps: list[BrowserStep] | None = None
    business_decision: BusinessDecision | None = None
    script_funding: (
        Literal[
            "pending",
            "held",
            "uncertain",
            "unknown",
            "not_started",
            "settle",
            "spent",
            "released",
            "check_original",
            "sim_funds_short",
            "sim_daily_limit",
            "sim_monthly_limit",
            "sim_price",
            "sim_funds_discrepancy",
            "sim_missing_usage",
        ]
        | None
    ) = None
    receipt_retry_at: datetime | None = None
    receipt_problem: str | None = None
    id: UUID
    owner_actor_id: UUID
    session_id: UUID
    source_asset_id: UUID | None = None
    connection_id: UUID | None
    interaction_id: UUID | None
    digest: str
    status: Literal[
        "awaiting_approval",
        "pending_dispatch",
        "not_dispatched",
        "dispatching",
        "succeeded",
        "failed",
        "declined",
        "unknown",
        "expired",
    ]
    created_at: datetime
    updated_at: datetime
    detail: (
        CallDetail
        | HostCallDetail
        | RegistryScriptDetail
        | FormalFunctionDetail
        | FormalScriptDetail
        | DirectScriptDetail
        | FormalInstructionDetail
        | DirectInstructionDetail
        | ModelProbeCallDetail
        | RegisteredFunctionProbeDetail
        | FormalModelCallDetail
    )


class Calls(Strict):
    calls: list[Call]
