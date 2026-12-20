"""User-facing capability management and scoped model tool endpoint."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import (
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.workbench import (
    connection_changes,
    mcp_refresh,
    operation_defaults,
    operation_needs,
    resource_catalog,
    resource_grants,
    resource_handoffs,
    resource_history,
    resource_returns,
    skill_changes,
    skill_imports,
    skill_use,
)
from app.application.workbench.artifact_read_authority import (
    ArtifactConsent,
    ArtifactRestriction,
)
from app.application.workbench.artifact_read_authority import (
    manage as manage_artifact_read,
)
from app.application.workbench.external_history import ExternalHistory
from app.application.workbench.gateway_helpers import (
    available_helpers,
    check_output,
    descriptor,
)
from app.application.workbench.read_approvals import (
    read_approval,
    read_withdrawal,
    withdraw_read,
)
from app.application.workbench.resource_permissions import (
    decide_resource,
    resource_page,
    resource_receipt,
)
from app.bootstrap.workbench import (
    capability_service,
    knowbase_v2,
    web_workbench_store,
    workbench_store,
)
from app.domain.security import Principal
from app.domain.workbench.capabilities import (
    ActionDecision,
    CapabilityError,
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
)
from app.domain.workbench.connection_changes import (
    Change,
    ConnectionChange,
    ConnectionPreview,
    ConnectionReceipt,
)
from app.domain.workbench.connection_oauth import OAuthStart
from app.domain.workbench.connection_setup import ConnectionResult, ConnectionResults
from app.domain.workbench.errors import Forbidden, TestManagedInKnowlab, WorkbenchError
from app.domain.workbench.external_history import (
    HistoricalAccounts,
    HistoricalSubmission,
    HistoricalSubmissions,
    ReceiptAction,
)
from app.domain.workbench.formal_method_calls import (
    FormalMethodCatalogResponse,
    FormalMethodInvocations,
)
from app.domain.workbench.formal_method_generated import MethodRef
from app.domain.workbench.mcp_refresh import RefreshPage, RefreshReceipt, RefreshRequest
from app.domain.workbench.method_search import DirectoryBrowse, PlanningQuery
from app.domain.workbench.operation_defaults import (
    DefaultChange,
    DefaultReceipt,
    OperationDefaults,
)
from app.domain.workbench.operation_labels import Correction, Label
from app.domain.workbench.operation_needs import (
    HELPER,
    OperationDecision,
    OperationNeed,
    OperationNeeds,
    OperationStop,
)
from app.domain.workbench.read_approvals import (
    ReadApproval,
    ReadWithdrawal,
    ReadWithdrawalReceipt,
)
from app.domain.workbench.registry_sources import (
    RegisteredSource,
    SourceDraft,
    SourceRevision,
)
from app.domain.workbench.resource_catalog import PersonalResourcePage, ResourceSearch
from app.domain.workbench.resource_grants import GrantFilters, Grants
from app.domain.workbench.resource_handoffs import (
    HandoffChoice,
    HandoffReceipt,
    HandoffRequest,
)
from app.domain.workbench.resource_history import (
    UsageDetail,
    UsageFilters,
    UsagePage,
    VisibilityChoice,
    VisibilityReceipt,
)
from app.domain.workbench.resource_permissions import (
    ResourceDecision,
    ResourcePage,
    ResourceReceipt,
)
from app.domain.workbench.resource_returns import (
    ResourceLocation,
    ResourceReturn,
    ResourceTarget,
)
from app.domain.workbench.skill_changes import (
    Action as SkillDecision,
)
from app.domain.workbench.skill_changes import (
    SkillChange,
    SkillImpact,
    SkillReceipt,
)
from app.domain.workbench.skill_execution import observed_status, public_result
from app.domain.workbench.skill_installation import (
    SkillConfirmation,
    SkillPage,
    SkillPreview,
)
from app.domain.workbench.source_tasks import SourceTaskConfirmation, SourceTaskInput
from app.domain.workbench.wording_turn import (
    Approval as WordingApproval,
)
from app.domain.workbench.wording_turn import (
    Offer as WordingOffer,
)
from app.domain.workbench.wording_turn import (
    Target as WordingTarget,
)
from app.domain.workbench.wording_turn import (
    WordingReceipt,
)
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.workbench_routes import (
    _actor,
    _http,
    require_workbench_enabled,
)
from app.interfaces.http.middleware.auth import (
    get_web_current_user,
    get_web_knowbase_token_provider,
)

router = APIRouter(
    tags=["Capabilities"], dependencies=[Depends(require_workbench_enabled)]
)


def service(db: AsyncSession = Depends(get_db_session)):
    return capability_service(web_workbench_store(db))


def method_read_service(db: AsyncSession = Depends(get_db_session)):
    # The owner can manage a specific pending trial action; test Tasks stay
    # hidden from the ordinary browser task/session listing.
    return capability_service(workbench_store(db))


def formal_service(svc=Depends(service)):
    from app.application.workbench.formal_method_calls import FormalMethodCalls

    return FormalMethodCalls(svc)


@router.get(
    "/workbench/method-skill-center/sources/{source_id}",
    response_model=list[RegisteredSource],
)
async def program_versions(
    source_id: UUID,
    response: Response,
    revision: int = Query(ge=1, le=2147483647),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The program detail opens only versions of the selected, still-visible row."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await svc.repo.program_versions(_actor(user), source_id, revision)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.put(
    "/workbench/method-skill-center/sources/{source_id}/{version}",
    response_model=RegisteredSource,
)
async def register_direct_source(
    source_id: UUID,
    body: SourceDraft,
    response: Response,
    version: int = Path(ge=1, le=2147483647),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        async with svc.repo.transaction():
            return await svc.repo.register_direct_revision(
                _actor(user), source_id, version, body
            )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.delete("/workbench/method-skill-center/sources/{source_id}/{version}")
async def withdraw_direct_source(
    source_id: UUID,
    version: int = Path(ge=1, le=2147483647),
    digest: str = Query(pattern=r"^sha256:[a-f0-9]{64}$"),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        async with svc.repo.transaction():
            await svc.repo.withdraw_direct_source(
                _actor(user), source_id, version, digest
            )
        return {"withdrawn": True}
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
        row = await svc.repo.direct_revision(_actor(user), source_id, version, digest)
        if row["kind"] != "script":
            from app.domain.workbench.errors import NotFound

            raise NotFound("Program not found")
        return row
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/sessions/{session_id}/method-skill-center/source-tasks/preview"
)
async def preview_source_task(
    session_id: UUID,
    body: SourceTaskInput,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    from app.application.workbench.source_tasks import preview

    try:
        snap = await preview(svc, _actor(user), session_id, body)
        return {
            "source": snap.source,
            "arguments": snap.arguments,
            "quote": {k: v for k, v in snap.quote.items() if k != "credential_id"},
            "budget_limit": snap.budget_limit,
            "approval_digest": snap.task_columns()["pack_digest"],
        }
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/workbench/sessions/{session_id}/method-skill-center/source-tasks")
async def execute_source_task(
    session_id: UUID,
    body: SourceTaskConfirmation,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    from app.application.workbench.source_tasks import submit

    try:
        return await submit(svc, _actor(user), session_id, body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/workbench/planning/methods/browse")
async def browse_directory(
    response: Response,
    body: DirectoryBrowse,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    from app.application.workbench.directory_browse import browse

    response.headers["Cache-Control"] = "private, no-store"
    try:
        registry = svc.formal_sources.registry
        async with registry.repo.transaction(independent=True):
            subject = await registry.repo.subject_of_actor(_actor(user))
        if not subject:
            raise Forbidden("No registered workbench owner")
        return await browse(registry, subject, "planning", body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/workbench/planning/methods")
async def list_planning_methods(
    response: Response,
    body: PlanningQuery,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await svc.formal_sources.registry.planning_versions(
            _actor(user), limit, offset, query=body
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/workbench/planning/methods/declaration")
async def planning_declaration(
    response: Response,
    body: MethodRef,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await svc.formal_sources.registry.planning_declaration(
            _actor(user), body
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/workbench/method-skill-center/returns", response_model=ResourceLocation)
async def locate_resource(
    response: Response,
    body: ResourceTarget,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Only a click in an authorized usage or grant record issues a temporary locator."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await resource_returns.issue(svc, _actor(user), user.subject, body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/returns/{reference}", response_model=ResourceReturn
)
async def resolved_resource(
    response: Response,
    reference: UUID,
    project_id: UUID,
    session_id: UUID,
    commission_id: UUID,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The original commission rechecks the selected receipt and its current display rights."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await resource_returns.resolve(
            svc,
            _actor(user),
            user.subject,
            reference,
            project_id,
            session_id,
            commission_id,
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/workbench/method-skill-center/grants/search", response_model=Grants)
async def personal_grants(
    response: Response,
    body: GrantFilters,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The center and its usage detail look up the original qualification or decision."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await resource_grants.search(svc, _actor(user), user.subject, body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/workbench/method-skill-center/usage/search", response_model=UsagePage)
async def usage_history(
    response: Response,
    body: UsageFilters,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Both center views page the same authorized calls and skill reads."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await resource_history.history(svc.repo, _actor(user), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/usage/{record_id}", response_model=UsageDetail
)
async def usage_receipt(
    response: Response,
    record_id: UUID,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Read the allowed part of a selected record, never the raw connector payload."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await resource_history.detail(svc.repo, _actor(user), record_id)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/usage/{record_id}/visibility",
    response_model=VisibilityReceipt,
)
async def usage_visibility(
    response: Response,
    record_id: UUID,
    body: VisibilityChoice,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Hide or restore a single result on the owner's personal list."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        async with svc.repo.transaction():
            return await svc.repo.set_usage_visibility(_actor(user), record_id, body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/resources/search",
    response_model=PersonalResourcePage,
)
async def personal_resources(
    response: Response,
    body: ResourceSearch,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The shared center requests one owner-scoped resource page, never a method catalog."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await resource_catalog.search(
            svc.repo, _actor(user), body, platform_skills=svc.platform_skills
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/sessions/{session_id}/formal-methods",
    response_model=FormalMethodCatalogResponse,
)
async def available_formal_methods(
    session_id: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(formal_service),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await svc.catalog(_actor(user), str(session_id))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/sessions/{session_id}/formal-method-calls",
    response_model=FormalMethodInvocations,
)
async def formal_method_call_history(
    session_id: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(formal_service),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return {"calls": await svc.list_calls(_actor(user), str(session_id))}
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/connections/{asset_id}/credential",
    response_model=Asset,
    response_model_exclude_unset=True,
)
async def renew_connection(
    asset_id: UUID,
    body: ConnectionRenew,
    handoff: UUID | None = None,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await svc.renew(_actor(user), str(asset_id), body, handoff=handoff)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/workbench/method-skill-center/connections/{asset_id}/operations/wording")
async def wording_review(
    asset_id: UUID,
    response: Response,
    revision: int = Query(ge=1),
    name: str = Query(min_length=1, max_length=128),
    descriptor_digest: str = Query(pattern="^[a-f0-9]{64}$"),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
) -> WordingOffer | WordingReceipt:
    """Only the connection owner can preview the exact transfer or inspect the original charge."""
    from app.application.workbench.wording_turns import personal

    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await personal(
            svc,
            _actor(user),
            asset_id,
            WordingTarget(
                revision=revision, name=name, descriptor_digest=descriptor_digest
            ),
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/workbench/method-skill-center/connections/{asset_id}/operations/wording")
async def approve_wording(
    asset_id: UUID,
    body: WordingApproval,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
) -> WordingReceipt:
    """User confirms one private description and the cost ceiling on the center's account page."""
    from app.application.workbench.wording_turns import personal

    response.headers["Cache-Control"] = "private, no-store"
    try:
        return WordingReceipt.model_validate(
            await personal(svc, _actor(user), asset_id, body)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/workbench/method-skill-center/connections/{asset_id}/operations/labels")
async def amend_personal_operation(
    asset_id: UUID,
    body: Correction,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
) -> Label:
    """Only the account owner can edit the wording of one private operation."""
    from app.application.workbench.operation_labels import correct_private

    try:
        return await correct_private(svc, _actor(user), str(asset_id), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/services/{service_id}/operations",
    response_model=PublicOperations,
    response_model_exclude_unset=True,
)
async def public_operations(
    service_id: UUID,
    response: Response,
    revision: int = Query(ge=1),
    basis: str = Query(pattern=r"^[a-f0-9]{64}$"),
    q: str = Query("", max_length=110),
    offset: int = Query(0, ge=0, le=100),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The shared center inspects a reviewed service before connecting any account."""
    from app.application.workbench.public_operations import personal_page

    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await personal_page(
            svc, _actor(user), service_id, revision, basis, q, offset
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/installations/{kind}",
    response_model=InstallationView,
    response_model_exclude_unset=True,
)
async def installation_view(
    kind: Literal["connection", "skill"],
    response: Response,
    q: str = Query("", max_length=110),
    after: UUID | None = None,
    service_id: UUID | None = None,
    asset_id: UUID | None = None,
    revision: int | None = Query(None, ge=1),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Only the shared center opens one account or Skill, or its matching add form."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await svc.installation(
            _actor(user),
            kind,
            asset_id,
            revision,
            q=q,
            after=after,
            service_id=service_id,
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


def history_page(at, after):
    if (at is None) != (after is None):
        raise CapabilityError("Incomplete history cursor")


@router.get(
    "/workbench/capabilities/external-accounts", response_model=HistoricalAccounts
)
async def external_accounts(
    response: Response,
    status: Literal["active", "disabled", "reauth_required", "disconnected"]
    | None = None,
    at: AwareDatetime | None = None,
    after: UUID | None = None,
    limit: int = Query(20, ge=1, le=50),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Workbench external agents panel. Only the signed-in person's retained accounts."""
    response.headers["Cache-Control"] = "no-store"
    try:
        history_page(at, after)
        return await ExternalHistory(svc).accounts(
            _actor(user), status, at, after, limit
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/capabilities/external-accounts/{connection_id}/submissions",
    response_model=HistoricalSubmissions,
)
async def external_submissions(
    connection_id: UUID,
    response: Response,
    at: AwareDatetime | None = None,
    after: UUID | None = None,
    limit: int = Query(20, ge=1, le=50),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Show original work and receipt status without exposing submission inputs."""
    response.headers["Cache-Control"] = "no-store"
    try:
        history_page(at, after)
        return await ExternalHistory(svc).submissions(
            _actor(user), str(connection_id), at, after, limit
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/capabilities/external-accounts/{connection_id}/submissions/{call_id}",
    response_model=HistoricalSubmission,
)
async def external_receipt(
    connection_id: UUID,
    call_id: UUID,
    body: ReceiptAction,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Check one existing submission or explicitly request cancellation from its history."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await ExternalHistory(svc).act(
            _actor(user), str(connection_id), str(call_id), body
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/connections/{asset_id}/impact",
    response_model=ConnectionPreview,
)
async def connection_impact(
    asset_id: UUID,
    action: Change,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The shared account panel previews affected choices and unresolved calls."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        result, _ = await connection_changes.preview(
            svc, _actor(user), str(asset_id), action
        )
        return result
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/connections/{asset_id}/changes",
    response_model=ConnectionReceipt,
)
async def change_connection(
    asset_id: UUID,
    body: ConnectionChange,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Apply the confirmed preview from the center or a historical account."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await connection_changes.change(svc, _actor(user), str(asset_id), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/connections/{asset_id}/changes/{operation_id}",
    response_model=ConnectionReceipt,
)
async def read_connection_change(
    asset_id: UUID,
    operation_id: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Recover the original acknowledgement without changing state or resending."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await svc.repo.mcp_connection_receipt(
            _actor(user), str(asset_id), operation_id
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/connections/{asset_id}/refreshes",
    response_model=RefreshPage,
)
async def refresh_history(
    asset_id: UUID,
    response: Response,
    before: UUID | None = None,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The account panel lists the owner's prior results, including older notices."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        await svc.repo.capability_asset(_actor(user), str(asset_id))
        return await svc.repo.refresh_page(_actor(user), asset_id, before)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/connections/{asset_id}/refreshes/{discovery_id}/seen"
)
async def receive_refresh_notice(
    asset_id: UUID,
    discovery_id: UUID,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Acknowledge this change notice without retrying a listing or unblocking a tool."""
    try:
        async with svc.repo.transaction():
            await svc.repo.receive_refresh(_actor(user), asset_id, discovery_id)
        return {}
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/connections/{asset_id}/refresh",
    response_model=RefreshReceipt,
)
async def refresh_connection(
    asset_id: UUID,
    body: RefreshRequest,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The account panel requests a new listing or recovers the original request."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await mcp_refresh.refresh(svc, _actor(user), str(asset_id), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/connections/{asset_id}/refresh/{operation_id}",
    response_model=RefreshReceipt,
)
async def connection_refresh_receipt(
    asset_id: UUID,
    operation_id: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Read the original receipt after an interrupted response without discovery."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await svc.repo.refresh_receipt(_actor(user), str(asset_id), operation_id)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/connections/{asset_id}/defaults",
    response_model=OperationDefaults,
)
async def view_connection_defaults(
    asset_id: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The connection panel edits a single account with separate chat and work columns."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        view, _, _ = await operation_defaults.inspect(svc, _actor(user), asset_id)
        return view
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.put(
    "/workbench/method-skill-center/connections/{asset_id}/defaults",
    response_model=DefaultReceipt,
)
async def save_connection_defaults(
    asset_id: UUID,
    body: DefaultChange,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Store exactly the reviewed operations. Existing selections are immutable here."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await operation_defaults.save(svc, _actor(user), asset_id, body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/skill-discovery", response_model=DiscoverySettings
)
async def read_discovery(
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The Skill tab shows the defaults for future chat and work sessions."""
    response.headers["Cache-Control"] = "private, no-store"
    return await svc.repo.discovery_settings(_actor(user))


@router.put(
    "/workbench/method-skill-center/skill-discovery", response_model=DiscoverySettings
)
async def change_discovery(
    body: DiscoveryUpdate,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """Save a reviewed revision from the Skill tab without touching open sessions."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await svc.repo.update_discovery(_actor(user), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/workbench/method-skill-center/handoffs", response_model=HandoffReceipt)
async def begin_maintenance(
    body: HandoffRequest,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The conversation panel or a specific permission card opens maintenance."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await resource_handoffs.issue(svc, _actor(user), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/handoffs/{reference}", response_model=HandoffReceipt
)
async def maintenance_progress(
    reference: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The center and original window check the same receipt on return."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await resource_handoffs.resolve(svc, _actor(user), reference)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/handoffs/{reference}/cancel",
    response_model=HandoffReceipt,
)
async def cancel_maintenance(
    reference: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The center closes an open request without changing the original selection."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await resource_handoffs.cancel(svc, _actor(user), reference)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/handoffs/{reference}/choice",
    response_model=HandoffReceipt,
)
async def record_choice(
    reference: UUID,
    body: HandoffChoice,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The center records an explicitly reviewed version. Does not select it for execution."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await resource_handoffs.choose(svc, _actor(user), reference, body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/authorizations/{operation_id}/cancel",
    response_model=ConnectionResult,
)
async def cancel_authorization(
    operation_id: UUID,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await svc.oauth.cancel(_actor(user), operation_id)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/workbench/method-skill-center/authorizations")
async def start_authorization(
    body: OAuthStart,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        result = await svc.oauth.start(_actor(user), body)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/workbench/capabilities/oauth/{provider_id}/callback")
async def finish_connection_oauth(
    provider_id: str,
    request: Request,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    params = request.query_params
    if (
        any(len(params.getlist(k)) > 1 for k in ("state", "iss", "code", "error"))
        or not 1 <= len(params.get("state", "")) <= 128
        or len(params.get("code", "")) > 4096
        or ("code" in params and "error" in params)
    ):
        raise _http(WorkbenchError("Invalid authorization response"))
    try:
        location = await svc.oauth.finish(
            _actor(user),
            provider_id,
            params["state"],
            params.get("iss"),
            params.get("code"),
            "error" in params,
            provider_failure="error" in params
            and params.get("error") != "access_denied",
        )
        return RedirectResponse(
            location,
            status_code=303,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/connection-results",
    response_model=ConnectionResults,
)
async def connection_results(
    before: UUID | None = None,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await svc.repo.setup_results(_actor(user), before)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/connection-results/{operation_id}",
    response_model=ConnectionResult,
)
async def connection_result(
    operation_id: UUID,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await svc.repo.setup_result(_actor(user), operation_id)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/connections",
    status_code=201,
    response_model=Asset,
    response_model_exclude_unset=True,
)
async def create_connection(
    body: ConnectionCreate,
    handoff: UUID | None = None,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await svc.create_connection(_actor(user), body, handoff=handoff)
    except WorkbenchError as exc:
        raise _http(exc) from exc


_SKILL_IMPORTS = "/workbench/method-skill-center/skill-imports"


@router.post(
    _SKILL_IMPORTS,
    response_model=SkillPage,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "$id": "urn:sunmoon:knowbench:skill-preview",
                        **SkillPreview.model_json_schema(),
                    }
                }
            },
        }
    },
)
async def preview_skill_import(
    request: Request,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 3 * 1024 * 1024:
            return Response(status_code=413)
        raw.extend(chunk)
    try:
        body = SkillPreview.model_validate_json(raw)
    except ValidationError:
        return JSONResponse(
            {"detail": "Invalid Skill preview request"}, status_code=422
        )
    try:
        return await skill_imports.preview(svc, _actor(user), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(_SKILL_IMPORTS + "/{preview_id}", response_model=SkillPage)
async def skill_import_page(
    preview_id: UUID,
    response: Response,
    search: str = Query("", max_length=100),
    offset: int = Query(0, ge=0, le=50),
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        async with svc.repo.transaction():
            return skill_imports.page(
                await svc.repo.skill_import(_actor(user), preview_id), search, offset
            )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.delete(_SKILL_IMPORTS + "/{preview_id}", status_code=204)
async def cancel_skill_import(
    preview_id: UUID,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        async with svc.repo.transaction():
            await svc.repo.stage_skill_import(_actor(user), preview_id, None, None)
        return Response(status_code=204)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    _SKILL_IMPORTS + "/{preview_id}/confirm",
    status_code=201,
    response_model=Asset,
    response_model_exclude_unset=True,
)
async def confirm_skill_import(
    preview_id: UUID,
    body: SkillConfirmation,
    handoff: UUID | None = None,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await skill_imports.install(
            svc, _actor(user), preview_id, body, handoff=handoff
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    _SKILL_IMPORTS + "/results/{operation_id}",
    response_model=Asset,
    response_model_exclude_unset=True,
)
async def skill_import_receipt(
    operation_id: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        async with svc.repo.transaction():
            return await skill_imports.receipt(svc, _actor(user), operation_id)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/method-skill-center/skills/{asset_id}/instructions", response_model=str
)
async def installed_instructions(
    asset_id: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await svc.installed_instructions(_actor(user), str(asset_id))
    except WorkbenchError as exc:
        raise _http(exc) from exc


_SKILLS = "/workbench/method-skill-center/skills"


@router.get(_SKILLS + "/{asset_id}/impact", response_model=SkillImpact)
async def skill_impact(
    asset_id: UUID,
    action: SkillDecision,
    response: Response,
    target: UUID | None = None,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        async with svc.repo.transaction():
            return (
                await skill_changes.preview(
                    svc, _actor(user), str(asset_id), action, target
                )
            )[0]
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(_SKILLS + "/{asset_id}/decisions", response_model=SkillReceipt)
async def change_skill(
    asset_id: UUID,
    body: SkillChange,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await skill_changes.change(svc, _actor(user), str(asset_id), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(_SKILLS + "/decisions/{operation_id}", response_model=SkillReceipt)
async def find_skill_decision(
    operation_id: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        async with svc.repo.transaction():
            return await skill_changes.receipt(svc.repo, _actor(user), operation_id)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/sessions/{session_id}/operation-needs", response_model=OperationNeeds
)
async def list_operation_needs(
    session_id: UUID,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await operation_needs.list_for_session(
            svc, _actor(user), str(session_id)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/sessions/{session_id}/operation-needs/{need_id}",
    response_model=OperationNeed,
)
async def decide_operation_need(
    session_id: UUID,
    need_id: UUID,
    body: OperationDecision,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await operation_needs.decide(
            svc, _actor(user), str(session_id), need_id, body
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/sessions/{session_id}/operation-needs/{need_id}/stop",
    response_model=OperationNeed,
)
async def stop_waiting_operation(
    session_id: UUID,
    need_id: UUID,
    body: OperationStop,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await operation_needs.stop_waiting(
            svc, _actor(user), str(session_id), need_id, body
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/sessions/{session_id}/capabilities",
    response_model=Selection,
    response_model_exclude_unset=True,
)
async def get_selection(
    session_id: UUID,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await svc.selection(_actor(user), str(session_id))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.put(
    "/workbench/sessions/{session_id}/capabilities",
    response_model=Selection,
    response_model_exclude_unset=True,
)
async def put_selection(
    session_id: UUID,
    body: SelectionPut,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await svc.save_selection(_actor(user), str(session_id), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/sessions/{session_id}/capability-calls",
    response_model=Calls,
    response_model_exclude_unset=True,
)
async def list_calls(
    session_id: UUID,
    call_id: UUID | None = None,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        calls = await svc.calls(
            _actor(user), str(session_id), str(call_id) if call_id else None
        )
        return {"calls": calls}
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/workbench/capability-calls/{call_id}/artifact-read")
async def preview_artifact_read(
    call_id: UUID,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
):
    response.headers["Cache-Control"] = "no-store"
    try:
        return await manage_artifact_read(svc, _actor(user), call_id)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/workbench/capability-calls/{call_id}/artifact-read")
async def confirm_artifact_read(
    call_id: UUID,
    body: ArtifactConsent,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
):
    try:
        return await manage_artifact_read(svc, _actor(user), call_id, consent=body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.put("/workbench/capability-calls/{call_id}/artifact-read/{node_id}")
async def narrow_artifact_read(
    call_id: UUID,
    node_id: UUID,
    body: ArtifactRestriction,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
):
    try:
        return await manage_artifact_read(
            svc, _actor(user), call_id, restriction=body, node_id=node_id
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


class PinnedParentApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    expires_at: AwareDatetime
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


@router.get("/workbench/capability-calls/{call_id}/knowbase-read")
async def preview_knowbase_read(
    call_id: UUID,
    user: Principal = Depends(get_web_current_user),
    user_token: Callable[[], Awaitable[str]] = Depends(get_web_knowbase_token_provider),
    svc=Depends(method_read_service),
):
    from app.application.errors.exceptions import AppException
    from app.application.workbench.knowbase_method_read import (
        pending_read,
        verified_receipt,
    )
    from app.infrastructure.external.knowbase_client import KnowbaseRefused

    try:
        pending = await pending_read(svc, _actor(user), call_id)
        leaf = pending["read"]["path"][-1]["call_id"]
        result = await svc.data_function.client.method_receipt(await user_token(), leaf)
        return {
            **pending,
            "receipt": None if result is None else verified_receipt(result, pending),
        }
    except KnowbaseRefused as exc:
        raise AppException(
            status_code=exc.status,
            code=exc.code,
            msg="KnowBase could not verify the original consent",
        ) from exc
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/workbench/capability-calls/{call_id}/knowbase-read")
async def approve_knowbase_read(
    call_id: UUID,
    body: PinnedParentApproval,
    user: Principal = Depends(get_web_current_user),
    user_token: Callable[[], Awaitable[str]] = Depends(get_web_knowbase_token_provider),
    svc=Depends(method_read_service),
):
    from app.application.workbench.knowbase_method_read import (
        pending_read,
        verified_receipt,
    )
    from app.infrastructure.external.knowbase_client import KnowbaseRefused

    try:
        request = await pending_read(svc, _actor(user), call_id, for_consent=True)
        if request["subject_digest"] != body.subject_digest:
            raise Forbidden("Consent does not match the displayed method read")
        expiry = body.expires_at
        if not datetime.now(UTC) < expiry <= request["expires_at"]:
            raise Forbidden("Consent expiry exceeds the pending read window")
        expected = request.get("material_sha256")
        if expected is not None and body.sha256 != expected:
            raise Forbidden("Consent must use the confirmed material digest")
        result = await svc.data_function.client.approve_method_read(
            await user_token(), request["read"], body.sha256, expiry
        )
        return verified_receipt(result, request, sha256=body.sha256, expiry=expiry)
    except KnowbaseRefused as exc:
        from app.application.errors.exceptions import AppException

        raise AppException(
            status_code=exc.status,
            code=exc.code,
            msg="KnowBase refused the method read consent",
        ) from exc
    except WorkbenchError as exc:
        raise _http(exc) from exc


class MethodWithdrawal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: UUID
    revision: int = Field(ge=1, strict=True)
    preview_id: UUID


@router.post("/workbench/knowbase-method-reads/{grant_id}/{method_call_id}/withdraw")
async def revoke_knowbase_read(
    grant_id: UUID,
    method_call_id: UUID,
    body: MethodWithdrawal,
    user_token: Callable[[], Awaitable[str]] = Depends(get_web_knowbase_token_provider),
    client=Depends(knowbase_v2),
):
    from app.application.errors.exceptions import AppException
    from app.infrastructure.external.knowbase_client import KnowbaseRefused

    try:
        from app.application.workbench.knowbase_method_read import parse_receipt

        result = await client.revoke_method_read(
            await user_token(),
            str(grant_id),
            str(method_call_id),
            body.model_dump(mode="json"),
        )
        receipt = parse_receipt(result)
        if (
            receipt.grant_id != grant_id
            or receipt.method_call_id != method_call_id
            or receipt.revision != body.revision
            or receipt.preview_id != body.preview_id
            or receipt.withdrawal_id != body.operation_id
            or receipt.state != "revoked"
            or receipt.revoked_at is None
        ):
            raise CapabilityError("Verify the original withdrawal receipt")
        return receipt.model_dump(mode="json")
    except WorkbenchError as exc:
        raise _http(exc) from exc
    except KnowbaseRefused as exc:
        raise AppException(
            status_code=exc.status,
            code=exc.code,
            msg="KnowBase refused to revoke the method consent",
        ) from exc


# The same approval card is opened from the original action or the owner's
# permission list. Reopening a receipt never invokes an adapter.
@router.get("/workbench/read-approvals/{approval_id}", response_model=ReadApproval)
async def show_read_approval(
    approval_id: UUID,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await read_approval(svc.repo, _actor(user), str(approval_id))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/read-approvals/{approval_id}/withdrawals",
    response_model=ReadWithdrawalReceipt,
)
async def stop_approved_reads(
    approval_id: UUID,
    body: ReadWithdrawal,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await withdraw_read(svc, _actor(user), str(approval_id), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/read-approvals/{approval_id}/withdrawals/{operation_id}",
    response_model=ReadWithdrawalReceipt,
)
async def find_read_withdrawal(
    approval_id: UUID,
    operation_id: UUID,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await read_withdrawal(
            svc.repo, _actor(user), str(approval_id), operation_id
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/capability-calls/{call_id}/decision",
    response_model=Call,
    response_model_exclude_unset=True,
)
async def decide_call(
    call_id: UUID,
    body: ActionDecision,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        owner = _actor(user)
        try:
            return await svc.decide(owner, str(call_id), body)
        except TestManagedInKnowlab:
            # Keep the existing owner/token-bound decision usable for trial
            # calls without exposing the parent Task through browser listings.
            trial_svc = method_read_service(svc.repo.session)
            call = await trial_svc.repo.capability_call(owner, str(call_id))
            if call["detail"].get("execution_kind") not in (
                "formal_mcp",
                "formal_a2a",
                "formal_probe",
                "formal_function",
                "formal_script",
                "formal_instruction",
            ):
                raise
            return await trial_svc.decide(owner, str(call_id), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/tasks/{task_id}/resource-permissions", response_model=ResourcePage
)
async def resource_requests(
    task_id: UUID, user: Principal = Depends(get_web_current_user), svc=Depends(service)
):
    """工作台原委托、步骤和待办按同一请求号核对实际授权范围。"""
    try:
        return await resource_page(svc, _actor(user), str(task_id))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/tasks/{task_id}/resource-permissions/decisions",
    response_model=ResourceReceipt,
)
async def decide_resource_request(
    task_id: UUID,
    body: ResourceDecision,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """本人在原委托逐路径办理补授权、拒绝、重授或收回。"""
    try:
        return await decide_resource(svc, _actor(user), str(task_id), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/workbench/tasks/{task_id}/resource-permissions/decisions/{operation_id}",
    response_model=ResourceReceipt,
)
async def read_resource_decision(
    task_id: UUID,
    operation_id: UUID,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """断线与重开时按原委托、操作号查回本人决定。"""
    try:
        return await resource_receipt(
            svc, _actor(user), str(task_id), str(operation_id)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/workbench/capability-calls/{call_id}/artifacts/{index}")
async def script_artifact(
    call_id: UUID,
    index: int,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        call = await svc.repo.capability_call(_actor(user), str(call_id))
        result = call["detail"].get("result") or {}
        artifacts = result.get("artifacts", [])
        kind = call["detail"].get("execution_kind")
        if (
            kind not in ("skill_script", "formal_script", "registry_script")
            or kind in ("formal_script", "registry_script")
            and call["status"] != "succeeded"
            or not 0 <= index < len(artifacts)
        ):
            return Response(status_code=404)
        artifact = artifacts[index]
        return Response(
            base64.b64decode(artifact["data_base64"], validate=True),
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote(PurePosixPath(artifact["path"]).name, safe=""),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
            },
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/capability-calls/{call_id}/link",
    response_model=Call,
    response_model_exclude_unset=True,
)
async def control_local_action(
    call_id: UUID,
    body: LinkControl,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """原问题的本人回执卡请求暂停、恢复、停止或仅查原设备回执。"""
    from app.application.workbench.link_control import control

    try:
        return await control(svc, _actor(user), str(call_id), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/capability-calls/{call_id}/cancel",
    response_model=Call,
    response_model_exclude_unset=True,
)
async def stop_script(
    call_id: UUID, user: Principal = Depends(get_web_current_user), svc=Depends(service)
):
    try:
        return await svc.cancel_script(_actor(user), str(call_id))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/mcp/capabilities/{session_id}")
async def capability_rpc(
    session_id: UUID,
    request: Request,
    authorization: str | None = Header(default=None),
    svc=Depends(service),
):
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer":
        return Response(status_code=401)
    try:
        selected = await svc.runtime(str(session_id), token)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 70000:
                return Response(status_code=413)
        msg = json.loads(raw)
        if not isinstance(msg, dict):
            return Response(status_code=400)
        mid, method = msg.get("id"), msg.get("method")
        if mid is None:
            return Response(status_code=202)
        if method == "initialize":
            result = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "sunmoon-capabilities", "version": "1"},
            }
        elif method == "tools/list":
            from app.application.workbench.formal_session_tools import (
                FormalSessionTools,
            )

            tools = await FormalSessionTools(svc).available(
                selected["owner_actor_id"], selected["runtime"]
            )
            result = {
                "tools": [
                    {
                        "name": key,
                        "description": "Request user approval for "
                        + spec["tool"]["name"]
                        + ". "
                        + spec["tool"]["description"]
                        + (
                            " This call waits for user approval and returns the actual operation result. Never claim success before receiving it."
                            if selected["runtime"].get("method")
                            or spec.get("execution_kind")
                            in {"skill_script", "formal_probe", "formal_method_model"}
                            else " This stages the operation only; use action_result after approval. Never claim success while awaiting approval."
                        ),
                        "inputSchema": skill_use.input_schema(
                            spec, selected["runtime"].get("packages")
                        ),
                        # This broker only stages a local approval record. It does not
                        # run the remote operation or modify external resources.
                        "annotations": {
                            "readOnlyHint": False,
                            "destructiveHint": bool(selected["runtime"].get("method")),
                            "openWorldHint": bool(selected["runtime"].get("method")),
                        },
                    }
                    for key, spec in tools.items()
                ]
            }
            helpers = await available_helpers(svc.repo, selected["runtime"], tools)
            result["tools"].extend(
                descriptor(revision) for revision in helpers.values()
            )
        elif method == "tools/call":
            params = msg.get("params") or {}
            if not isinstance(params, dict):
                return Response(status_code=400)
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                raise Forbidden("Invalid tool arguments")
            if params.get("name") == HELPER:
                value = await operation_needs.propose(
                    svc, str(session_id), token, args, params.get("_meta")
                )
            elif params.get("name") in ("skill_files", "skill_read"):
                value = await svc.skill_resource(
                    str(session_id),
                    token,
                    args,
                    meta=params.get("_meta"),
                    listing=params["name"] == "skill_files",
                )
            elif params.get("name") == "action_result":
                async with svc.verified_helper(
                    str(session_id), token, "action_result", args, params.get("_meta")
                ) as (selected, revision, _):
                    if not selected["runtime"].get("tools") or selected["runtime"].get(
                        "formal_probe"
                    ):
                        raise Forbidden("Action result is outside the selected scope")
                    call = await svc.repo.capability_call(
                        selected["owner_actor_id"], str(UUID(args["call_id"]))
                    )
                    if call["session_id"] != str(session_id):
                        raise Forbidden("Call belongs to another conversation")
                    if (
                        call["detail"].get("method")
                        != selected["runtime"].get("method")
                        or call["detail"].get("execution_kind") == "formal_probe"
                    ):
                        raise Forbidden("Call belongs to another method execution")
                    if call["detail"].get("execution_kind") == "formal_method_model":
                        value = await svc.method_call_result(
                            str(session_id), token, call["id"]
                        )
                    else:
                        value = {
                            "call_id": call["id"],
                            "status": observed_status(call),
                            "result": public_result(
                                call["detail"].get("result"), call["id"]
                            ),
                        }
                    check_output(revision, value)
            else:
                value = await svc.request_call(
                    str(session_id),
                    token,
                    params.get("name"),
                    args,
                    meta=params.get("_meta"),
                )
                spec = selected["runtime"].get("tools", {}).get(params.get("name"), {})
                if selected["runtime"].get("method") or spec.get("execution_kind") in {
                    "skill_script",
                    "formal_probe",
                    "formal_method_model",
                }:
                    # Keep the standard tools/call open while the user approves.
                    # SSE comments keep intermediaries alive; the final JSON-RPC
                    # response is emitted only when an actual outcome is known.
                    return StreamingResponse(
                        method_call_stream(
                            svc, str(session_id), token, value["call_id"], mid
                        ),
                        media_type="text/event-stream",
                        headers={
                            "Cache-Control": "no-store",
                            "X-Accel-Buffering": "no",
                        },
                    )
            result = {
                "content": [
                    {"type": "text", "text": json.dumps(value, ensure_ascii=False)}
                ],
                "isError": False,
            }
            if isinstance(value, dict) and "image_base64" in value:
                image_data = value.pop("image_base64")
                result["content"] = [
                    {"type": "text", "text": json.dumps(value)},
                    {
                        "type": "image",
                        "data": image_data,
                        "mimeType": value["media_type"],
                    },
                ]
        else:
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {"code": -32601, "message": "Method not found"},
                }
            )
        return JSONResponse(
            jsonable_encoder({"jsonrpc": "2.0", "id": mid, "result": result}),
            headers={"Cache-Control": "no-store"},
        )
    except WorkbenchError as exc:
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": locals().get("mid"),
                "error": {"code": -32001, "message": exc.message},
            },
            status_code=403 if isinstance(exc, Forbidden) else 200,
        )
    except (ValueError, KeyError, TypeError):
        return Response(status_code=400)


async def method_call_stream(svc, session_id, token, call_id, mid):
    deadline = asyncio.get_running_loop().time() + 950
    while True:
        try:
            value = await svc.method_call_result(session_id, token, call_id)
        except WorkbenchError as exc:
            value = {
                "call_id": call_id,
                "status": "authorization_changed",
                "message": exc.message,
            }
        if value["status"] not in (
            "awaiting_approval",
            "pending_dispatch",
            "dispatching",
        ):
            result = {
                "content": [
                    {"type": "text", "text": json.dumps(value, ensure_ascii=False)}
                ],
                "isError": value["status"] != "succeeded",
            }
            yield (
                "event: message\ndata: "
                + json.dumps({"jsonrpc": "2.0", "id": mid, "result": result})
                + "\n\n"
            )
            return
        if asyncio.get_running_loop().time() >= deadline:
            result = {
                "content": [
                    {
                        "type": "text",
                        "text": "Operation outcome is unknown; inspect its receipt before retrying.",
                    }
                ],
                "isError": True,
            }
            yield (
                "event: message\ndata: "
                + json.dumps({"jsonrpc": "2.0", "id": mid, "result": result})
                + "\n\n"
            )
            return
        yield ": waiting for operation decision/result\n\n"
        await asyncio.sleep(1)


@router.get("/mcp/capabilities/{session_id}")
async def no_stream(session_id: UUID):
    return Response(status_code=405)


@router.delete("/mcp/capabilities/{session_id}")
async def disconnect_mcp(session_id: UUID):
    # MCP transport close does not revoke the user's connection.
    return Response(status_code=204)
