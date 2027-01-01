"""Resource library in the staff console. No installation or execution authority."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.application.classification_replica import Replica
from app.application.errors.exceptions import NotFoundError
from app.application.workbench.resource_catalog import current_catalog
from app.domain.specialty_display import SpecialtyVocabulary, vocabulary
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.public_specialties import (
    PublicEdit,
    PublicPage,
    PublicReceipt,
)
from app.domain.workbench.resource_catalog import Kind
from app.infrastructure.external.classification_sync import classification_client
from app.infrastructure.workbench import public_specialties as desk
from app.infrastructure.workbench.public_directory import authorize
from app.interfaces.endpoints.workbench_routes import _http
from app.interfaces.http.admin import review_sessions
from app.interfaces.http.admin.review_sessions import DB, SID, Login, Staff, private

router = APIRouter(
    prefix="/admin/v1/resource-specialties", dependencies=[Depends(private)]
)


@router.get("")
async def public_specialties(
    db: DB,
    staff: Staff,
    kind: Kind,
    term: str = Query("", max_length=110),
    unclassified: bool = False,
    page: int = Query(1, ge=1),
    revision: str | None = Query(None, pattern="^[0-9a-f]{64}$"),
) -> PublicPage:
    """Load visible public entries and their corrections for comparison."""
    try:
        return await desk.directory(db, staff, kind, term, unclassified, page, revision)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/choices")
async def public_specialty_choices(
    staff: Staff, kind: Kind, replica: Replica | None = Depends(classification_client)
) -> SpecialtyVocabulary:
    """The editor checks published codes independently of the resource revision."""
    authorize(staff, kind)
    return vocabulary(await current_catalog(replica))


@router.post("")
async def correct_public_specialty(
    db: DB,
    staff: Staff,
    sid: SID,
    login: Login,
    body: PublicEdit,
    replica: Replica | None = Depends(classification_client),
) -> PublicReceipt:
    """Confirm one reviewed edit after checking live responsibility again."""
    try:
        return await desk.correct(
            db,
            staff,
            body,
            replica,
            lambda: review_sessions.check_current(sid, staff, login),
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/receipts/{operation}")
async def public_specialty_receipt(
    db: DB, staff: Staff, operation: UUID
) -> PublicReceipt:
    """Recover only this operator's original result within the current scope."""
    try:
        result = await desk.original(db, staff, operation)
        if not result:
            raise NotFoundError()
        return result
    except WorkbenchError as exc:
        raise _http(exc) from exc
