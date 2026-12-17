"""Work queue for runtime incidents. A session and assignment never travel in a link."""

import asyncio
import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import AwareDatetime
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.runtime_issue import (
    Category,
    Change,
    Claim,
    Cursor,
    Disposition,
    Handover,
    Inspection,
    Page,
    Peer,
    Queue,
)
from app.application.errors.exceptions import AppException, ForbiddenError
from app.domain.security import BrowserSession, Principal
from app.infrastructure.security.staff import selected_staff
from app.infrastructure.storage.postgres import get_db_session, get_postgres
from app.infrastructure.storage.redis import get_redis
from app.infrastructure.workbench import issue_evidence
from app.infrastructure.workbench import runtime_issues as service
from app.interfaces.http.middleware.auth import (
    admin_auth_service,
    get_admin_browser_session,
    live_staff,
    require_knowbench_admin,
)
from core.config import get_settings

settings = get_settings()
profile = settings.browser_profile("admin")
Staff = Annotated[Principal, Depends(require_knowbench_admin)]
Login = Annotated[BrowserSession, Depends(get_admin_browser_session)]
SID = Annotated[str, Cookie(alias=profile.session_cookie_name)]
DB = Annotated[AsyncSession, Depends(get_db_session)]
PRIVATE = {"Cache-Control": "private, no-store"}
# Short-lived pointers in the same protected session store, never sent to clients.
PRESENCE = settings.app_slug + ":runtime-presence:"


def private(response: Response):
    response.headers.update(PRIVATE)


router = APIRouter(prefix="/admin/v1/runtime-issues", dependencies=[Depends(private)])


async def _current(
    sid: str, actor: UUID | None, original: BrowserSession | None = None
):
    raw = await admin_auth_service.get_browser_session(sid)
    if not actor or not raw or raw.principal.actor_id != actor:
        raise ForbiddenError(code="assignment_changed")
    roles = await live_staff(
        raw, settings, authority=admin_auth_service, session_id=sid
    )
    current = selected_staff(raw, roles)
    if current.principal.roles != (service.ROLE,) or (original and current != original):
        raise ForbiddenError(code="assignment_changed")
    return current.principal


@router.get("")
async def runtime_queue(
    staff: Staff,
    sid: SID,
    db: DB,
    queue: Queue = "mine",
    category: Category | None = None,
    issue_id: UUID | None = None,
    since: AwareDatetime | None = None,
    after: UUID | None = None,
    due: AwareDatetime | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 15,
) -> Page:
    if due and not after:
        raise AppException("invalid_cursor", 422)
    page = await service.queue_page(
        db,
        staff,
        queue,
        category=category,
        issue_id=issue_id,
        since=since,
        cursor=Cursor(issue_id=after, due_at=due) if after else None,
        limit=limit,
    )
    await get_redis().client.set(PRESENCE + str(staff.actor_id), sid, ex=120)
    return page


async def _peer(actor: UUID):
    sid = await get_redis().client.get(PRESENCE + str(actor))
    if not sid:
        raise ForbiddenError(code="target_unavailable")
    return await _current(sid, actor)


@router.get("/{issue_id}/peers")
async def runtime_peers(
    issue_id: UUID, assignment: UUID, staff: Staff, db: DB
) -> list[Peer]:
    await service.inspect_issue(db, staff, issue_id, assignment)
    candidates = {}
    async for key in get_redis().client.scan_iter(match=PRESENCE + "*", count=50):
        actor = UUID(key.removeprefix(PRESENCE))
        if actor == staff.actor_id or actor in candidates:
            continue
        try:
            candidate = await _peer(actor)
        except ForbiddenError:
            continue
        candidates[actor] = Peer(
            actor_id=actor, name=candidate.display_name or str(actor)[:8]
        )
    return sorted(candidates.values(), key=lambda item: (item.name, item.actor_id))


@router.post("/{issue_id}/claim")
async def runtime_claim(
    issue_id: UUID, staff: Staff, db: DB, body: Claim, sid: SID, login: Login
) -> Change:
    async def recheck():
        await _current(sid, staff.actor_id, login)

    return await service.assign(db, staff, issue_id, body, recheck=recheck)


@router.get("/{issue_id}")
async def runtime_detail(
    issue_id: UUID,
    staff: Staff,
    db: DB,
    before_claim: Annotated[int | None, Query(ge=1, lt=2**63)] = None,
    current_assignment: UUID | None = None,
) -> Inspection:
    if before_claim is not None and current_assignment is None:
        raise AppException("invalid_cursor", 422)
    return await service.inspect_issue(
        db,
        staff,
        issue_id,
        before_claim=before_claim,
        current_assignment=current_assignment,
    )


@router.post("/{issue_id}/handover")
async def runtime_handover(
    issue_id: UUID, staff: Staff, db: DB, body: Handover, sid: SID, login: Login
) -> Change:
    await service.inspect_issue(db, staff, issue_id, body.assignment_id)
    target = await _peer(body.target)

    async def recheck():
        if await _peer(body.target) != target:
            raise ForbiddenError(code="target_unavailable")
        await _current(sid, staff.actor_id, login)

    return await service.assign(
        db, staff, issue_id, body, target=target, recheck=recheck
    )


@router.post("/{issue_id}/dispositions")
async def runtime_disposition(
    issue_id: UUID, staff: Staff, db: DB, body: Disposition, sid: SID, login: Login
) -> Change:
    """Runtime queue. Record an outcome or request evidence for the current assignment."""

    async def recheck():
        await _current(sid, staff.actor_id, login)

    return await issue_evidence.disposition(db, staff, issue_id, body, recheck=recheck)


@router.get("/{issue_id}/receipt")
async def runtime_receipt(
    issue_id: UUID, assignment: UUID, staff: Staff, db: DB
) -> Response:
    item = await service.inspect_issue(db, staff, issue_id, assignment, "receipt")
    # Only a status receipt for this attempt, never the original work files.
    payload = item.model_dump_json(
        include={
            "task_id",
            "attempt_id",
            "step_number",
            "observed_state",
            "observed_at",
            "task_revision",
            "turn_request_id",
            "facts",
        }
    )
    return Response(
        content=payload,
        media_type="application/json",
        headers={
            **PRIVATE,
            "Content-Disposition": 'attachment; filename="status.json"',
        },
    )


@router.get("/{issue_id}/stream")
async def runtime_stream(
    issue_id: UUID,
    assignment: UUID,
    request: Request,
    staff: Staff,
    login: Login,
    sid: SID,
) -> StreamingResponse:
    async with get_postgres().session_factory() as db:
        await service.inspect_issue(db, staff, issue_id, assignment, "watch")

    async def watch():
        # Control frames only. Every read of actual evidence uses the protected route.
        while not await request.is_disconnected():
            try:
                actor = await _current(sid, staff.actor_id, login)
                async with get_postgres().session_factory() as db:
                    observed = await service.inspect_issue(
                        db, actor, issue_id, assignment, "watch"
                    )
            except AppException:
                yield "event: unavailable\ndata: {}\n\n"
                return
            control = json.dumps({"revision": observed.summary.revision})
            yield f"event: current\ndata: {control}\n\n"
            await asyncio.sleep(5)

    return StreamingResponse(
        watch(),
        media_type="text/event-stream",
        headers={**PRIVATE, "X-Accel-Buffering": "no"},
    )
