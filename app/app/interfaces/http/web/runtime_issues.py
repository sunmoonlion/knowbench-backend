"""Issue reports from the authenticated owner's original task."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.runtime_issue import (
    Acknowledgement,
    Change,
    OriginalReport,
    Progress,
    Reply,
    Report,
    ReportList,
    Reports,
    Snapshot,
)
from app.application.errors.exceptions import ForbiddenError
from app.domain.security import Principal
from app.infrastructure.storage.postgres import get_db_session
from app.infrastructure.workbench import issue_evidence
from app.infrastructure.workbench.runtime_issues import legacy_receipt, reports
from app.interfaces.endpoints.workbench_routes import require_workbench_enabled
from app.interfaces.http.middleware.auth import get_web_current_user

router = APIRouter(
    prefix="/workbench", dependencies=[Depends(require_workbench_enabled)]
)
DB = Annotated[AsyncSession, Depends(get_db_session)]
Owner = Annotated[Principal, Depends(get_web_current_user)]


def _owner(user: Principal, response: Response) -> UUID:
    response.headers["Cache-Control"] = "private, no-store"
    if user.surface != "web" or not user.actor_id:
        raise ForbiddenError()
    return user.actor_id


@router.get("/tasks/{task_id}/issues")
async def task_issues(
    task_id: UUID, user: Owner, db: DB, response: Response
) -> Reports:
    return await reports(db, _owner(user, response), task_id)


@router.post("/tasks/{task_id}/issues")
async def report_task_issue(
    task_id: UUID, user: Owner, db: DB, response: Response, body: Report
) -> Acknowledgement:
    """Recover a previously recorded operation from the retired expert dialog."""
    return await legacy_receipt(db, _owner(user, response), task_id, body)


@router.get("/issues")
async def issue_preview(
    user: Owner,
    db: DB,
    response: Response,
    task_id: UUID | None = None,
    request_id: UUID | None = None,
    event_id: UUID | None = None,
    file_event_id: UUID | None = None,
    file_index: int | None = None,
) -> Snapshot:
    """Chat, Work, Home and Expert. Preview an original status without sending a report."""
    return await issue_evidence.preview(
        db,
        _owner(user, response),
        task_id,
        request_id,
        event_id,
        file_event_id,
        file_index,
    )


@router.post("/issues")
async def submit_issue(
    user: Owner,
    db: DB,
    response: Response,
    body: OriginalReport,
    task_id: UUID | None = None,
    request_id: UUID | None = None,
    event_id: UUID | None = None,
    file_event_id: UUID | None = None,
    file_index: int | None = None,
) -> Acknowledgement:
    return await issue_evidence.original_report(
        db,
        _owner(user, response),
        task_id,
        request_id,
        body,
        event_id,
        file_event_id,
        file_index,
    )


@router.get("/issues/submissions/{operation_id}")
async def report_receipt(
    operation_id: UUID, user: Owner, db: DB, response: Response
) -> Acknowledgement:
    return await issue_evidence.find_report(db, _owner(user, response), operation_id)


@router.get("/issues/mine")
async def my_reports(
    user: Owner, db: DB, response: Response, after: UUID | None = None
) -> ReportList:
    """Home. Find the owner's conclusions even after access to the underlying work ends."""
    return await issue_evidence.my_reports(db, _owner(user, response), after)


@router.get("/issues/{issue_id}")
async def issue_progress(
    issue_id: UUID, user: Owner, db: DB, response: Response
) -> Progress:
    return await issue_evidence.progress(db, _owner(user, response), issue_id)


@router.post("/issues/{issue_id}/answers")
async def answer_evidence(
    issue_id: UUID, user: Owner, db: DB, response: Response, body: Reply
) -> Change:
    return await issue_evidence.reply(db, _owner(user, response), issue_id, body)
