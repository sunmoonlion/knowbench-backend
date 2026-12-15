"""Issue reports from the authenticated owner's original task."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.runtime_issue import Acknowledgement, Report, Reports
from app.application.errors.exceptions import ForbiddenError
from app.domain.security import Principal
from app.infrastructure.storage.postgres import get_db_session
from app.infrastructure.workbench.runtime_issues import report, reports
from app.interfaces.endpoints.workbench_routes import require_workbench_enabled
from app.interfaces.http.middleware.auth import get_web_current_user

router = APIRouter(
    prefix="/workbench/tasks", dependencies=[Depends(require_workbench_enabled)]
)
DB = Annotated[AsyncSession, Depends(get_db_session)]
Owner = Annotated[Principal, Depends(get_web_current_user)]


def _owner(user: Principal, response: Response) -> UUID:
    response.headers["Cache-Control"] = "private, no-store"
    if user.surface != "web" or not user.actor_id:
        raise ForbiddenError()
    return user.actor_id


@router.get("/{task_id}/issues")
async def task_issues(
    task_id: UUID, user: Owner, db: DB, response: Response
) -> Reports:
    return await reports(db, _owner(user, response), task_id)


@router.post("/{task_id}/issues")
async def report_task_issue(
    task_id: UUID, user: Owner, db: DB, response: Response, body: Report
) -> Acknowledgement:
    return await report(db, _owner(user, response), task_id, body)
