"""Work queue for runtime incidents. A session and assignment never travel in a link."""

import asyncio
import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import AwareDatetime

from app.application.dto.runtime_issue import (
    Category,
    Change,
    Claim,
    Cursor,
    Disposition,
    Handover,
    Inspection,
    InterventionCommand,
    InterventionReceipt,
    Page,
    Peer,
    Queue,
)
from app.application.errors.exceptions import AppException, ForbiddenError
from app.infrastructure.storage.postgres import get_postgres
from app.infrastructure.workbench import issue_evidence, issue_interventions
from app.infrastructure.workbench import runtime_issues as service
from app.interfaces.http.admin.review_sessions import (
    DB,
    SID,
    Login,
    ReviewerSessions,
    Staff,
    check_current,
    private,
)

PRIVATE = {"Cache-Control": "private, no-store"}
reviewers = ReviewerSessions(service.ROLE)


router = APIRouter(prefix="/admin/v1/runtime-issues", dependencies=[Depends(private)])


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
    await reviewers.remember(staff, sid)
    return page


@router.get("/{issue_id}/peers")
async def runtime_peers(
    issue_id: UUID, assignment: UUID, staff: Staff, db: DB
) -> list[Peer]:
    await service.inspect_issue(db, staff, issue_id, assignment)
    candidates = [
        Peer(actor_id=actor, name=candidate.display_name or str(actor)[:8])
        async for actor, candidate in reviewers.online({staff.actor_id})
    ]
    return sorted(candidates, key=lambda item: (item.name, item.actor_id))


@router.post("/{issue_id}/claim")
async def runtime_claim(
    issue_id: UUID, staff: Staff, db: DB, body: Claim, sid: SID, login: Login
) -> Change:
    async def recheck():
        await check_current(sid, staff, login)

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
    target = await reviewers.peer(body.target)

    async def recheck():
        if await reviewers.peer(body.target) != target:
            raise ForbiddenError(code="target_unavailable")
        await check_current(sid, staff, login)

    return await service.assign(
        db, staff, issue_id, body, target=target, recheck=recheck
    )


@router.post("/{issue_id}/dispositions")
async def runtime_disposition(
    issue_id: UUID, staff: Staff, db: DB, body: Disposition, sid: SID, login: Login
) -> Change:
    """Runtime queue. Record an outcome or request evidence for the current assignment."""

    async def recheck():
        await check_current(sid, staff, login)

    return await issue_evidence.disposition(db, staff, issue_id, body, recheck=recheck)


@router.post("/{issue_id}/program-decisions")
async def runtime_program_decision(
    issue_id: UUID,
    staff: Staff,
    db: DB,
    body: InterventionCommand,
    sid: SID,
    login: Login,
) -> InterventionReceipt:
    """The assigned desk confirms a reviewed restriction or a separate reopening."""

    async def recheck():
        await check_current(sid, staff, login)

    return await issue_interventions.decide(db, staff, issue_id, body, recheck=recheck)


@router.get("/{issue_id}/program-decisions/{operation}")
async def runtime_program_receipt(
    issue_id: UUID, operation: UUID, staff: Staff, db: DB
) -> InterventionReceipt:
    """The same operator recovers a lost response without repeating a decision."""
    return await issue_interventions.receipt(db, staff, issue_id, operation)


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
                actor = await check_current(sid, staff, login)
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
