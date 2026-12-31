"""KnowBase prices a release, hands it off once and recovers by original number."""

from uuid import UUID

from fastapi import APIRouter, Depends, Response

from app.application.errors.exceptions import AppException, NotFoundError
from app.application.workbench.library_organization import accept, receipt, review
from app.bootstrap.workbench import capability_service
from app.domain.organization_delivery import ORDERS, Offer, Order, Quote, Result
from app.domain.workbench.errors import NotFound, WorkbenchError
from app.infrastructure.security.relation_auth import (
    require_library_organization,
    require_library_quote,
)
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.internal.center_owner import Database
from app.interfaces.http.internal.host_guard import internal_host_only


def private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(
    prefix=ORDERS.removeprefix("/api"),
    dependencies=[
        Depends(internal_host_only),
        Depends(private),
    ],
)


@router.post("/quote", dependencies=[Depends(require_library_quote)])
async def library_organization_price(body: Quote, session: Database) -> Offer:
    repo = WorkbenchRepository(session)
    try:
        async with repo.transaction():
            return await review(capability_service(repo), body)
    except WorkbenchError:
        raise AppException("library_executor_unavailable", 409) from None


@router.post("/orders", dependencies=[Depends(require_library_organization)])
async def organize_release(body: Order, session: Database) -> Result:
    try:
        return await accept(capability_service(WorkbenchRepository(session)), body)
    except WorkbenchError:
        raise AppException("library_approval_changed", 409) from None


@router.get("/orders/{operation}", dependencies=[Depends(require_library_organization)])
async def recover_organization(operation: UUID, session: Database) -> Result:
    try:
        return await receipt(WorkbenchRepository(session), operation)
    except NotFound:
        raise NotFoundError() from None
    except WorkbenchError:
        raise AppException("organization_receipt_unconfirmed", 409) from None
