"""KnowLab tool step ③, under the author's exchanged web identity only."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response

from app.application.errors.exceptions import ForbiddenError
from app.application.workbench.workshop_editor import edit
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.workshop_editor import EditorCommand, EditorReply
from app.interfaces.endpoints.capability_dependencies import method_read_service
from app.interfaces.endpoints.workbench_routes import _http, require_workbench_enabled
from app.interfaces.http.internal.center_owner import Database, exchanged_user
from app.interfaces.http.internal.host_guard import internal_host_only
from core.config import get_settings

router = APIRouter(
    prefix="/internal/v1/knowbot-runtime",
    dependencies=[Depends(internal_host_only), Depends(require_workbench_enabled)],
)


async def author(
    session: Database,
    response: Response,
    authorization: str = Header(default=""),
    x_owner_digest: str = Header(default=""),
) -> str:
    response.headers["Cache-Control"] = "private, no-store"
    user = await exchanged_user(
        session, authorization, x_owner_digest, get_settings().workshop_editor_client
    )
    if not user:
        raise ForbiddenError()
    return str(user.id)


@router.post("/program-editor/{workdraft}/{draft}")
async def workshop_program(
    workdraft: UUID,
    draft: UUID,
    body: EditorCommand,
    request: Request,
    owner: Annotated[str, Depends(author)],
    svc=Depends(method_read_service),
) -> EditorReply:
    """Edit, test or reconcile a candidate selected by KnowLab's tool draft service."""
    try:
        proof = digest(await request.json())
        result = await edit(svc, owner, workdraft, draft, body)
        return EditorReply(
            workdraft_id=workdraft, draft_id=draft, request_digest=proof, result=result
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc
