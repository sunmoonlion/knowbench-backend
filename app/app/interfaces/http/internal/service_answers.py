"""The owner authorizes. A separate KnowService worker can only look up that call."""

from uuid import UUID

from fastapi import APIRouter, Depends, Response

from app.application.errors.exceptions import AppException, NotFoundError
from app.application.workbench.service_answers import accept, receipt, review
from app.bootstrap.workbench import capability_service
from app.domain.service_answer import Accept, Answer, Price, Review
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import NotFound, WorkbenchError
from app.infrastructure.security.relation_auth import require_answer_receipt
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.internal.center_owner import Database, Owner
from app.interfaces.http.internal.host_guard import internal_host_only

router = APIRouter(prefix="/internal/v1", dependencies=[Depends(internal_host_only)])


@router.post("/center/service-answers/review")
async def check_price(body: Review, actor: Owner, session: Database) -> Price:
    if actor is None:
        raise NotFoundError()
    repo = WorkbenchRepository(session)
    try:
        async with repo.transaction():
            price, _, _ = await review(
                capability_service(repo), str(actor), body.question_hash
            )
            return price
    except (CapabilityError, WorkbenchError):
        raise AppException("service_model_unavailable", 409) from None


@router.post("/center/service-answers")
async def answer(body: Accept, actor: Owner, session: Database) -> Answer:
    if actor is None:
        raise NotFoundError()
    try:
        return await accept(
            capability_service(WorkbenchRepository(session)), str(actor), body
        )
    except (CapabilityError, WorkbenchError):
        raise AppException("service_answer_changed", 409) from None


@router.get(
    "/knowbot-runtime/service-receipts/{actor}/{message}/{operation}",
    dependencies=[Depends(require_answer_receipt)],
)
async def recover(
    actor: UUID, message: UUID, operation: UUID, session: Database, response: Response
) -> Answer:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await receipt(
            WorkbenchRepository(session), str(actor), message, operation
        )
    except NotFound:
        raise NotFoundError() from None
