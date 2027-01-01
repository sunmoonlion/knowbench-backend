"""Program versions, environment requests and approved workbench runs."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import AwareDatetime

from app.application.classification_replica import Replica
from app.application.workbench import (
    explanation_permissions,
    program_assistance,
    program_controls,
    program_drafts,
    program_environment_requests,
    program_inbox,
    program_recommendations,
    program_samples,
    program_trials,
    resource_catalog,
    source_tasks,
)
from app.application.workbench.capabilities import Capabilities
from app.domain.security import Principal
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.explanation_permissions import (
    ExplanationPermission,
    PermissionCommand,
)
from app.domain.workbench.method_capabilities import SampleComparison, SampleQuery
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
    ProgramTarget,
    Recommendation,
    RecommendationReceipt,
)
from app.domain.workbench.program_drafts import (
    CandidateReview,
    DraftDecision,
    DraftEdit,
    DraftPage,
    DraftTarget,
    ProgramDraft,
)
from app.domain.workbench.program_inbox import (
    AvailableOriginals,
    OriginalDecision,
    OriginalReceipt,
)
from app.domain.workbench.program_inspection import (
    InspectionRequest,
    ProgramInspection,
    inspect_candidate,
)
from app.domain.workbench.registry_sources import (
    ProgramEnvironmentRequest,
    ProgramEnvironmentRequestCommand,
    ProgramEnvironmentStatus,
    RegisteredSource,
    SelectEnvironment,
    SourceRevision,
)
from app.domain.workbench.source_tasks import (
    DraftApproval,
    DraftSample,
    TrialApproval,
    TrialOffer,
    TrialReceipt,
    TrialSample,
    TrialStop,
    trial_target,
)
from app.infrastructure.external.classification_sync import classification_client
from app.interfaces.endpoints.capability_dependencies import (
    method_read_service,
    service,
)
from app.interfaces.endpoints.program_reference_routes import Workshop
from app.interfaces.endpoints.workbench_routes import _actor, _http
from app.interfaces.http.middleware.auth import get_web_current_user

router = APIRouter()

_ORIGINAL = "/workbench/sessions/{session_id}/capability-calls/{call_id}/original"


@router.get(_ORIGINAL, response_model=OriginalReceipt)
async def original_receipt(
    session_id: UUID,
    call_id: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The original question checks the destination or recovers an unanswered download."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_inbox.inspect(svc, _actor(user), session_id, call_id)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(_ORIGINAL, response_model=OriginalReceipt)
async def original_decision(
    session_id: UUID,
    call_id: UUID,
    body: OriginalDecision,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The owner accepts one exact download or clears that action's temporary copy."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_inbox.decide(svc, _actor(user), session_id, call_id, body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/sources/{source_id}",
    response_model=list[ProgramListing],
)
async def program_versions(
    source_id: UUID,
    response: Response,
    revision: int = Query(ge=1, le=2147483647),
    user: Principal = Depends(get_web_current_user),
    svc: Capabilities = Depends(service),
    replica: Replica | None = Depends(classification_client),
) -> list[ProgramListing]:
    """The program detail opens only versions of the selected, still-visible row."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await resource_catalog.program_versions(
            svc, _actor(user), user.subject, source_id, revision, replica
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


_RECOMMENDATIONS = "/workbench/method-skill-center/program-recommendations"


@router.post(_RECOMMENDATIONS, response_model=RecommendationReceipt)
async def recommend_program(
    body: Recommendation,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The shared center records a maintainer's choice for new selections."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_recommendations.change(svc.repo, _actor(user), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(_RECOMMENDATIONS + "/{operation}", response_model=RecommendationReceipt)
async def program_recommendation_receipt(
    operation: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The center recovers the owner's exact decision after a lost response."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_recommendations.receipt(svc.repo, _actor(user), operation)
    except WorkbenchError as exc:
        raise _http(exc) from exc


_DRAFTS = "/workbench/method-skill-center/program-drafts"
_ASSISTANCE = _DRAFTS + "/{draft}/assistance"


@router.post(_ASSISTANCE + "/review")
async def program_review(
    draft: UUID,
    body: AssistanceRequest,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
) -> AssistanceQuote | AssistanceReceipt:
    """The editor displays the exact outgoing excerpt and cost before any inference."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_assistance.review(svc, _actor(user), draft, body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(_ASSISTANCE)
async def authorize_program_assistance(
    draft: UUID,
    body: AssistanceApproval,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
) -> AssistanceReceipt:
    """The author approves a single bounded executor request in the current draft."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return AssistanceReceipt.model_validate(
            await program_assistance.review(svc, _actor(user), draft, body)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(_ASSISTANCE)
async def program_suggestion(
    draft: UUID,
    response: Response,
    operation: UUID | None = None,
    before: UUID | None = None,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
) -> AssistanceReceipt | None:
    """Reopen the last suggestion, inspect a pending charge or page to an older one."""
    response.headers["Cache-Control"] = "private, no-store"
    if operation and before:
        raise HTTPException(status_code=422, detail="Choose one position")
    try:
        return await program_assistance.history(
            svc.repo, _actor(user), draft, operation, before
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(_ASSISTANCE + "/explanation")
async def explanation_permission(
    draft: UUID,
    body: PermissionCommand,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
) -> ExplanationPermission | None:
    """The author reviews, withdraws or uses a one-time permission on draft reopen."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await explanation_permissions.manage(svc, _actor(user), draft, body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(_ASSISTANCE + "/{operation}/decisions")
async def decide_program_suggestion(
    draft: UUID,
    operation: UUID,
    body: AssistanceChoice,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
) -> AssistanceReceipt:
    """The author applies a checked proposal to a draft or dismisses only the proposal."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_assistance.choose(
            svc.repo, _actor(user), draft, operation, body
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/program-inspections",
    response_model=ProgramInspection,
)
def inspect_program(
    body: InspectionRequest,
    response: Response,
    user: Principal = Depends(get_web_current_user),
):
    """Preview the current editor text without loading a saved program or executing it."""
    _actor(user)
    response.headers["Cache-Control"] = "private, no-store"
    return inspect_candidate(body)


@router.get(_DRAFTS, response_model=DraftPage)
async def draft_page(
    response: Response,
    before: AwareDatetime | None = None,
    after: UUID | None = None,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The center's new-program panel lists only the caller's unfinished work."""
    response.headers["Cache-Control"] = "private, no-store"
    if (before is None) != (after is None):
        raise HTTPException(status_code=422, detail="Both cursor fields are required")
    return await svc.repo.recent_drafts(_actor(user), before, after)


@router.get(_DRAFTS + "/{draft}", response_model=ProgramDraft)
async def open_draft(
    draft: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Resume editing or reconcile the original save without performing it again."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_drafts.read(svc.repo, _actor(user), draft)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.put(_DRAFTS + "/{draft}", response_model=ProgramDraft)
async def edit_draft(
    draft: UUID,
    body: DraftEdit,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The editor autosaves incomplete text against the last acknowledged revision."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_drafts.write(svc.repo, _actor(user), draft, body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(_DRAFTS + "/{draft}/decisions", response_model=ProgramDraft)
async def decide_draft(
    draft: UUID,
    body: DraftDecision,
    response: Response,
    replica: Replica | None = Depends(classification_client),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Close a reviewed draft by discarding it or registering one private version."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_drafts.decide(
            svc, _actor(user), draft, body, replica=replica
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/sources/{source_id}/{version}/control",
    response_model=ProgramControl,
)
async def program_control(
    source_id: UUID,
    workshop: Workshop,
    response: Response,
    version: int = Path(ge=1, le=2147483647),
    digest: str = Query(pattern=r"^sha256:[a-f0-9]{64}$"),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """An owner opening a version can review its status and the affected uses."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_controls.preview(
            svc.repo,
            _actor(user),
            ProgramTarget(source_id=source_id, version=version, digest=digest),
            workshop=workshop.inventory,
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/program-controls", response_model=ProgramReceipt
)
async def change_program(
    body: ProgramChange,
    workshop: Workshop,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The shared center confirms the exact impact shown to the owner."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_controls.change(
            svc, _actor(user), body, workshop=workshop.inventory
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/program-controls/{operation}",
    response_model=ProgramReceipt,
)
async def program_change_receipt(
    operation: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """After disconnection the center reads the original decision without another write."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_controls.receipt(svc.repo, _actor(user), operation)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/program-controls/{operation}/seen",
    response_model=ProgramReceipt,
)
async def see_program_change(
    operation: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Acknowledge version notices through the receipt actually reviewed."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_controls.receipt(
            svc.repo, _actor(user), operation, seen=True
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/sources/{source_id}/{version}",
    response_model=SourceRevision,
)
async def read_direct_source(
    source_id: UUID,
    response: Response,
    version: int = Path(ge=1, le=2147483647),
    digest: str = Query(pattern=r"^sha256:[a-f0-9]{64}$"),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        row = await svc.repo.direct_revision(
            _actor(user), source_id, version, digest, management=True
        )
        if row["kind"] != "script":
            from app.domain.workbench.errors import NotFound

            raise NotFound("Program not found")
        return SourceRevision.from_row(row)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/environment-requests",
    response_model=ProgramEnvironmentRequest,
)
async def submit_program_environment_request(
    body: ProgramEnvironmentRequestCommand,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_environment_requests.submit(svc, _actor(user), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/sources/{source_id}/{version}/environment-request",
    response_model=ProgramEnvironmentStatus,
)
async def program_environment_request_for_revision(
    source_id: UUID,
    response: Response,
    version: int = Path(ge=1, le=2147483647),
    digest: str = Query(pattern=r"^sha256:[a-f0-9]{64}$"),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_environment_requests.get_for_revision(
            svc, _actor(user), source_id, version, digest
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/environment-selections",
    response_model=RegisteredSource,
)
async def select_program_environment(
    body: SelectEnvironment,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Only the maintainer's explicit confirmation creates a new pinned revision."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_environment_requests.select(svc, _actor(user), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


_TRIALS = "/workbench/method-skill-center/program-trials"


@router.get(_DRAFTS + "/{draft}/candidate", response_model=CandidateReview)
async def draft_candidate(
    draft: UUID,
    response: Response,
    revision: int = Query(ge=1, le=2147483647),
    stamp: str = Query(pattern=r"^[a-f0-9]{64}$"),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
):
    """The editor requests the saved sample interface, without creating or running it."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        async with svc.repo.transaction():
            source, _, _ = await program_drafts.candidate(
                svc.repo, _actor(user), draft, revision, stamp
            )
        return CandidateReview(
            source=source, baseline=source.program_contract.environment.is_baseline()
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


def _trial_target(
    digest: str = Query(pattern=r"^sha256:[a-f0-9]{64}$"),
    source_id: UUID | None = None,
    version: int | None = Query(None, ge=1, le=2147483647),
    draft_id: UUID | None = None,
    revision: int | None = Query(None, ge=1, le=2147483647),
    stamp: str | None = Query(None, pattern=r"^[a-f0-9]{64}$"),
):
    if source_id and version and not (draft_id or revision or stamp):
        return ProgramTarget(source_id=source_id, version=version, digest=digest)
    if draft_id and revision and stamp and not (source_id or version):
        return DraftTarget(
            draft_id=draft_id, revision=revision, stamp=stamp, digest=digest
        )
    raise HTTPException(
        422, "Choose one draft revision or a registered program version"
    )


@router.get(_TRIALS + "/originals", response_model=AvailableOriginals)
async def available_originals(
    response: Response,
    after: UUID | None = None,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """List the owner's unassigned, verified originals for the registered version's trial form."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_inbox.available(svc, _actor(user), after)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(_TRIALS + "/review", response_model=TrialOffer)
async def review_trial(
    body: TrialSample | DraftSample,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
):
    """Quote the version page's isolated sample without creating a run."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await source_tasks.preview(svc, _actor(user), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(_TRIALS, response_model=TrialReceipt)
async def start_trial(
    body: TrialApproval | DraftApproval,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
):
    """Accept one explicit approval and return its original receipt on retry."""
    response.headers["Cache-Control"] = "private, no-store"
    owner = _actor(user)
    try:
        await source_tasks.submit(svc, owner, body)
        pin = trial_target(body)
        return await program_trials.history(
            svc.repo, owner, pin, trial_id=body.trial_id
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(_TRIALS + "/comparison", response_model=SampleComparison)
async def compare_samples(
    response: Response,
    query: SampleQuery = Query(),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
):
    """Center version panel compares verified samples from two registrations."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_samples.review(svc.repo, _actor(user), query)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(_TRIALS, response_model=TrialReceipt | None)
async def trial_receipt(
    response: Response,
    pin: ProgramTarget | DraftTarget = Depends(_trial_target),
    trial_id: UUID | None = None,
    before: UUID | None = None,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
):
    """Recover a lost response or page through the author's pinned version."""
    response.headers["Cache-Control"] = "private, no-store"
    if trial_id and before:
        raise HTTPException(422, "Choose a receipt or a previous page")
    try:
        return await program_trials.history(
            svc.repo, _actor(user), pin, trial_id=trial_id, before=before
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(_TRIALS + "/{trial_id}/stop", response_model=TrialReceipt)
async def stop_trial(
    trial_id: UUID,
    body: TrialStop,
    response: Response,
    pin: ProgramTarget | DraftTarget = Depends(_trial_target),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
):
    """Request cancellation of the attempt currently shown by the version page."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_trials.stop(svc, _actor(user), pin, trial_id, body)
    except WorkbenchError as exc:
        raise _http(exc) from exc
