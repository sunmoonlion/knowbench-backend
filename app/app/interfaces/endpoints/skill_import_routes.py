"""The shared Skill importer owns preview, optional suggestion and install requests."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.application.classification_replica import Replica
from app.application.workbench import skill_imports, skill_suggestions
from app.domain.security import Principal
from app.domain.workbench.capability_contract import SkillImportResult
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.skill_installation import (
    SkillConfirmation,
    SkillPage,
    SkillPreview,
)
from app.domain.workbench.skill_suggestions import (
    SuggestionApproval,
    SuggestionOffer,
    SuggestionReceipt,
    SuggestionRequest,
)
from app.infrastructure.external.classification_sync import classification_client
from app.interfaces.endpoints.capability_dependencies import (
    method_read_service,
    service,
)
from app.interfaces.endpoints.workbench_routes import _actor, _http
from app.interfaces.http.middleware.auth import get_web_current_user

router = APIRouter()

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
            owner = _actor(user)
            return await skill_imports.present_page(
                svc.repo,
                owner,
                await svc.repo.skill_import(owner, preview_id),
                search,
                offset,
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
    response_model=SkillImportResult,
    response_model_exclude_unset=True,
)
async def confirm_skill_import(
    preview_id: UUID,
    body: SkillConfirmation,
    replica: Replica | None = Depends(classification_client),
    handoff: UUID | None = None,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    try:
        return await skill_imports.install(
            svc, _actor(user), preview_id, body, handoff=handoff, replica=replica
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    _SKILL_IMPORTS + "/results/{operation_id}",
    response_model=SkillImportResult,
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


_SUGGESTIONS = _SKILL_IMPORTS + "/{preview_id}/suggestions"


@router.post(_SUGGESTIONS + "/review")
async def review_suggestion(
    preview_id: UUID,
    body: SuggestionRequest,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
) -> SuggestionOffer | SuggestionReceipt:
    """The importer previews the exact release and cost or recovers an existing receipt."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await skill_suggestions.review(svc, _actor(user), preview_id, body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(_SUGGESTIONS)
async def approve_suggestion(
    preview_id: UUID,
    body: SuggestionApproval,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
) -> SuggestionReceipt:
    """Only explicit confirmation starts the approved model request, never an installation."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await skill_suggestions.review(svc, _actor(user), preview_id, body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(_SKILL_IMPORTS + "/suggestions/receipts")
async def read_suggestion(
    response: Response,
    preview_id: UUID | None = None,
    before: UUID | None = None,
    operation: UUID | None = None,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(method_read_service),
) -> SuggestionReceipt | None:
    """Reopen the latest or original request, including usage after expiry or cancellation."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        async with svc.repo.transaction():
            return await skill_suggestions.history(
                svc.repo, _actor(user), preview_id, operation, before
            )
    except WorkbenchError as exc:
        raise _http(exc) from exc
