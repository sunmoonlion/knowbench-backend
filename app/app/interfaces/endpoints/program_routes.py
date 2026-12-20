"""Program versions, environment requests and approved workbench runs."""

from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response

from app.application.workbench import program_environment_requests
from app.domain.security import Principal
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.registry_sources import (
    ProgramEnvironmentRequest,
    ProgramEnvironmentRequestCommand,
    ProgramEnvironmentStatus,
    RegisteredSource,
    SelectEnvironment,
    SourceDraft,
    SourceRevision,
)
from app.domain.workbench.source_tasks import SourceTaskConfirmation, SourceTaskInput
from app.interfaces.endpoints.capability_dependencies import service
from app.interfaces.endpoints.workbench_routes import _actor, _http
from app.interfaces.http.middleware.auth import get_web_current_user

router = APIRouter()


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
