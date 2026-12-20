"""KnowLab's embedded editor can act only on the selected tool candidate."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.workbench.explanation_permissions import (
    ExplanationPermission,
    PermissionCommand,
)
from app.domain.workbench.formal_method_generated import Strict
from app.domain.workbench.method_capabilities import AccessRequirement
from app.domain.workbench.program_assistance import (
    AssistanceApproval,
    AssistanceChoice,
    AssistanceQuote,
    AssistanceReceipt,
    AssistanceRequest,
)
from app.domain.workbench.program_drafts import (
    CandidateReview,
    DraftEdit,
    DraftTarget,
    ProgramDraft,
    WorkshopAdoption,
)
from app.domain.workbench.program_inspection import InspectionRequest, ProgramInspection
from app.domain.workbench.source_tasks import (
    DraftApproval,
    DraftSample,
    TrialOffer,
    TrialReceipt,
    TrialStop,
)


class Open(Strict):
    action: Literal["open"]


class Inspect(Strict):
    action: Literal["inspect"]
    body: InspectionRequest


class Save(Strict):
    action: Literal["save"]
    body: DraftEdit


class Revision(Strict):
    revision: int = Field(ge=1, le=2147483647, strict=True)
    stamp: str = Field(pattern=r"^[0-9a-f]{64}$")


class Candidate(Revision):
    action: Literal["candidate"]


class Discard(Revision):
    action: Literal["discard"]
    operation_id: UUID


class Adopt(Revision):
    action: Literal["adopt"]
    operation_id: UUID
    review: WorkshopAdoption


class CheckAdoption(Revision):
    """A lost adoption reply must be reconciled without replaying the command."""

    action: Literal["check_adoption"]
    operation_id: UUID
    review: WorkshopAdoption


class TrialReview(Strict):
    action: Literal["review_trial"]
    body: DraftSample


class TrialRun(Strict):
    action: Literal["approve_trial"]
    body: DraftApproval


class History(Strict):
    operation: UUID | None = None
    before: UUID | None = None

    @model_validator(mode="after")
    def one_position(self):
        if self.operation and self.before:
            raise ValueError("Use one history position")
        return self


class Trials(History):
    action: Literal["trials"]
    body: DraftTarget


class Stop(Strict):
    action: Literal["stop"]
    body: DraftTarget
    trial_id: UUID
    stop: TrialStop


class SuggestionReview(Strict):
    action: Literal["review_suggestion"]
    body: AssistanceRequest


class Suggest(Strict):
    action: Literal["request_suggestion"]
    body: AssistanceApproval


class Suggestions(History):
    action: Literal["suggestions"]


class Permission(Strict):
    action: Literal["explanation"]
    body: PermissionCommand


class Choose(Strict):
    action: Literal["choose"]
    operation: UUID
    body: AssistanceChoice


EditorCommand = Annotated[
    Open
    | Inspect
    | Save
    | Candidate
    | Discard
    | Adopt
    | CheckAdoption
    | TrialReview
    | TrialRun
    | Trials
    | Stop
    | SuggestionReview
    | Suggest
    | Suggestions
    | Permission
    | Choose,
    Field(discriminator="action"),
]


class WorkshopCandidate(CandidateReview):
    program_access: AccessRequirement | None


EditorResult = (
    ProgramDraft
    | WorkshopCandidate
    | ProgramInspection
    | TrialOffer
    | TrialReceipt
    | AssistanceQuote
    | AssistanceReceipt
    | ExplanationPermission
    | None
)


class EditorReply(Strict):
    workdraft_id: UUID
    draft_id: UUID
    request_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    result: EditorResult
