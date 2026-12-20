"""Program versions, environment requests and approved workbench runs."""

from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response

from app.application.workbench import program_controls, program_environment_requests
from app.domain.security import Principal
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.program_controls import (
    ProgramChange,
    ProgramControl,
    ProgramListing,
    ProgramReceipt,
    ProgramTarget,
)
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
    response_model=list[ProgramListing],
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


@router.get(
    "/workbench/method-skill-center/sources/{source_id}/{version}/control",
    response_model=ProgramControl,
)
async def program_control(
    source_id: UUID,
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
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/workbench/method-skill-center/program-controls", response_model=ProgramReceipt
)
async def change_program(
    body: ProgramChange,
    response: Response,
    user: Principal = Depends(get_web_current_user),
    svc=Depends(service),
):
    """The shared center confirms the exact impact shown to the owner."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await program_controls.change(svc, _actor(user), body)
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
