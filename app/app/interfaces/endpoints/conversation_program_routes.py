"""The workbench capability panel browses programs and edits new-conversation defaults."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.application.classification_replica import Replica
from app.application.workbench import conversation_programs as programs
from app.application.workbench.capabilities import Capabilities
from app.domain.security import Principal
from app.domain.workbench.conversation_programs import (
    ProgramDefaultReceipt,
    ProgramSearch,
    ReviewedDefaults,
    SaveProgramDefaults,
)
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.resource_catalog import ResourceQuery
from app.infrastructure.external.classification_sync import classification_client
from app.interfaces.endpoints.capability_dependencies import service
from app.interfaces.endpoints.workbench_routes import _actor, _http
from app.interfaces.http.middleware.auth import get_web_current_user

router = APIRouter(prefix="/workbench/method-skill-center")


def owner(response: Response, user: Principal = Depends(get_web_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    return _actor(user)


Actor = Annotated[str, Depends(owner)]


@router.post("/program-choices")
async def choices(
    request: Request,
    actor: Actor,
    body: ResourceQuery,
    svc: Capabilities = Depends(service),
    replica: Replica | None = Depends(classification_client),
) -> ProgramSearch:
    """Chat, work and their defaults choose matching entries in the author's versions."""
    if request.query_params:
        raise HTTPException(422, "unexpected_query_parameters")
    try:
        return await programs.search(svc.repo, actor, body, replica)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/program-defaults")
async def defaults(actor: Actor, svc=Depends(service)) -> ReviewedDefaults:
    """Show both sets of exact versions with their current availability."""
    try:
        return await programs.defaults(svc.repo, actor)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.put("/program-defaults")
async def save(
    body: SaveProgramDefaults, actor: Actor, svc=Depends(service)
) -> ProgramDefaultReceipt:
    """Save both new-conversation choices without modifying an existing session."""
    try:
        return await programs.save(svc.repo, actor, body)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/program-defaults/{operation}")
async def receipt(
    operation: UUID, actor: Actor, svc=Depends(service)
) -> ProgramDefaultReceipt:
    """Recover a lost response by owner and operation without a second write."""
    try:
        return await programs.receipt(svc.repo, actor, operation)
    except WorkbenchError as exc:
        raise _http(exc) from exc
