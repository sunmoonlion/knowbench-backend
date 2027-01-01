"""One set of capability schema roots shared by the exporter and contract checks."""

from app.domain.specialty_display import SpecialtyVocabulary
from app.domain.workbench.capabilities import (
    ActionDecision,
    ConnectionCreate,
    ConnectionRenew,
    DiscoverySettings,
    DiscoveryUpdate,
    LinkControl,
    SelectionPut,
)
from app.domain.workbench.capability_contract import (
    Asset,
    Call,
    Calls,
    InstallationView,
    PublicOperations,
    Selection,
    SkillImportResult,
)
from app.domain.workbench.connection_changes import (
    ConnectionChange,
    ConnectionPreview,
    ConnectionReceipt,
)
from app.domain.workbench.connection_oauth import OAuthStart
from app.domain.workbench.connection_setup import (
    ConnectionResult,
    ConnectionResults,
)
from app.domain.workbench.conversation_programs import (
    ProgramDefaultReceipt,
    ProgramSearch,
    ReviewedDefaults,
    SaveProgramDefaults,
)
from app.domain.workbench.external_history import (
    HistoricalAccounts,
    HistoricalSubmission,
    HistoricalSubmissions,
    ReceiptAction,
)
from app.domain.workbench.formal_method_calls import (
    FormalMethodCatalogResponse,
    FormalMethodInvocation,
    FormalMethodInvocations,
)
from app.domain.workbench.mcp_refresh import (
    RefreshPage,
    RefreshReceipt,
    RefreshRequest,
)
from app.domain.workbench.operation_defaults import (
    DefaultChange,
    DefaultReceipt,
    OperationDefaults,
)
from app.domain.workbench.operation_labels import Correction, Label, PublicCorrection
from app.domain.workbench.operation_needs import (
    OperationDecision,
    OperationNeed,
    OperationNeeds,
    OperationStop,
)
from app.domain.workbench.program_assistance import (
    AssistanceApproval,
    AssistanceChoice,
    AssistanceQuote,
    AssistanceReceipt,
    AssistanceRequest,
)
from app.domain.workbench.program_controls import (
    ProgramChange,
    ProgramControl,
    ProgramListing,
    ProgramReceipt,
    Recommendation,
    RecommendationReceipt,
)
from app.domain.workbench.program_drafts import (
    DraftDecision,
    DraftEdit,
    DraftPage,
    ProgramDraft,
)
from app.domain.workbench.program_inbox import (
    AvailableOriginals,
    OriginalDecision,
    OriginalReceipt,
)
from app.domain.workbench.program_inspection import InspectionRequest, ProgramInspection
from app.domain.workbench.program_references import DraftReferences, ProgramReferences
from app.domain.workbench.read_approvals import (
    ReadApproval,
    ReadWithdrawal,
    ReadWithdrawalReceipt,
)
from app.domain.workbench.registry_sources import (
    ProgramEnvironmentRequest,
    ProgramEnvironmentRequestCommand,
    ProgramEnvironmentStatus,
    SelectEnvironment,
)
from app.domain.workbench.resource_catalog import (
    PersonalResourcePage,
    ResourceEdit,
    ResourceSearch,
    SpecialtyReceipt,
)
from app.domain.workbench.resource_handoffs import (
    HandoffChoice,
    HandoffReceipt,
    HandoffRequest,
)
from app.domain.workbench.resource_permissions import (
    ResourceDecision,
    ResourcePage,
    ResourceReceipt,
)
from app.domain.workbench.skill_changes import (
    SkillChange,
    SkillImpact,
    SkillReceipt,
)
from app.domain.workbench.skill_installation import (
    SkillConfirmation,
    SkillPage,
    SkillPreview,
)
from app.domain.workbench.source_tasks import (
    TrialApproval,
    TrialOffer,
    TrialReceipt,
    TrialSample,
)
from app.domain.workbench.wording_turn import Approval, Offer, Target, WordingReceipt

MODELS = (
    TrialSample,
    TrialApproval,
    TrialOffer,
    TrialReceipt,
    AvailableOriginals,
    OriginalDecision,
    OriginalReceipt,
    Correction,
    Label,
    PublicCorrection,
    Approval,
    Offer,
    Target,
    WordingReceipt,
    ConnectionChange,
    ConnectionReceipt,
    ConnectionPreview,
    ConnectionResult,
    ConnectionResults,
    ConnectionCreate,
    OAuthStart,
    OperationDecision,
    OperationNeed,
    OperationNeeds,
    OperationStop,
    HandoffRequest,
    HandoffChoice,
    HandoffReceipt,
    HistoricalAccounts,
    HistoricalSubmissions,
    HistoricalSubmission,
    ReceiptAction,
    ConnectionRenew,
    SkillPreview,
    SkillPage,
    SkillConfirmation,
    SkillImpact,
    SkillChange,
    SkillReceipt,
    RefreshRequest,
    RefreshPage,
    RefreshReceipt,
    SelectionPut,
    ProgramSearch,
    ReviewedDefaults,
    SaveProgramDefaults,
    ProgramDefaultReceipt,
    DiscoverySettings,
    DiscoveryUpdate,
    OperationDefaults,
    DefaultChange,
    DefaultReceipt,
    ActionDecision,
    LinkControl,
    ReadApproval,
    ReadWithdrawal,
    ReadWithdrawalReceipt,
    ProgramEnvironmentRequestCommand,
    ProgramEnvironmentRequest,
    ProgramEnvironmentStatus,
    SelectEnvironment,
    ResourcePage,
    ResourceDecision,
    ProgramChange,
    InspectionRequest,
    ProgramInspection,
    AssistanceApproval,
    AssistanceChoice,
    AssistanceQuote,
    AssistanceReceipt,
    AssistanceRequest,
    DraftEdit,
    DraftDecision,
    ProgramDraft,
    DraftPage,
    ProgramControl,
    ProgramListing,
    ProgramReceipt,
    Recommendation,
    RecommendationReceipt,
    DraftReferences,
    ProgramReferences,
    ResourceReceipt,
    Asset,
    SkillImportResult,
    InstallationView,
    PersonalResourcePage,
    ResourceEdit,
    ResourceSearch,
    SpecialtyReceipt,
    SpecialtyVocabulary,
    PublicOperations,
    Selection,
    Call,
    Calls,
    FormalMethodCatalogResponse,
    FormalMethodInvocation,
    FormalMethodInvocations,
)
