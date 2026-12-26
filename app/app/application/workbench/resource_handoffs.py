"""Read the original task or selection without preparing a turn or granting access."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from app.application.workbench.commission_view import task_location
from app.application.workbench.resource_permissions import resource_page
from app.domain.workbench.capabilities import digest, external_account
from app.domain.workbench.errors import (
    Forbidden,
    IdempotencyConflict,
    NotFound,
    StaleStateVersion,
    TestManagedInKnowlab,
)
from app.domain.workbench.resource_handoffs import (
    HandoffChoice,
    HandoffReceipt,
    HandoffRequest,
    Kind,
    ReturnLocation,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def _origin(
    svc: Capabilities,
    owner: str,
    sid: str | UUID | None,
    task_id: str | UUID | None,
    key: str | None,
    need_id: UUID | None,
) -> tuple[ReturnLocation, str, bool, int | None, str | None]:
    repo = svc.repo
    project = commission = None
    group_revision = selection_revision = None
    task_facts = {}
    closed = False
    if task_id:
        task_id = str(task_id)
        location = await task_location(repo, owner, task_id)
        if sid and str(sid) != str(location["session_id"]):
            raise NotFound("Task moved")
        sid = str(location["session_id"])
        project = location["project_id"]
        commission = location["commission_id"]
        task = await repo.get_task(task_id, owner_actor_id=owner)
        task_facts = {
            k: str(task.get(k))
            for k in (
                "control_revision",
                "state_version",
                "active_attempt_id",
                "current_step",
                "accepted_plan_version",
            )
        }
        closed = task["state"] in (
            "SUCCEEDED",
            "REJECTED",
            "FAILED",
            "CANCELLED",
        ) or bool(task["cancel_requested_at"])
        if key:
            page = await resource_page(svc, owner, task_id)
            closed = closed or page.closed
            group = next((r for r in page.requests if r.request_id == key), None)
            if group and not group.fixed:
                group_revision = group.revision
    else:
        if not sid:
            raise NotFound("Conversation unavailable")
        sid = str(sid)
        session = await repo.get_session(sid, owner_actor_id=owner, visible_only=True)
        if session["kind"] not in ("chat", "work") or session["archived_at"]:
            raise NotFound("Conversation unavailable")
        project = session.get("project_id")
        if project:
            current = await repo.get_project(str(project), owner_actor_id=owner)
            if current["archived_at"]:
                raise NotFound("Project unavailable")
        elif session["kind"] != "chat":
            raise NotFound("Project unavailable")
        if need_id:
            from app.application.workbench.operation_needs import origin_hold

            need = await repo.operation_need(owner, sid, need_id)
            question = await repo.need_question(owner, sid, need.request_id)
            closed = bool(
                need.state != "open"
                or await repo.decided_need(owner, need.request_id)
                or await origin_hold(repo, session, need, question)
            )
    context = await repo.handoff_context(owner, sid)
    if not task_id:
        selection_revision = context["revision"]
    where = ReturnLocation.model_validate(
        dict(
            task_id=task_id,
            session_id=sid,
            project_id=project,
            commission_id=commission,
            request_id=key,
            need_id=need_id,
        )
    )
    facts = digest(
        [
            where.model_dump(mode="json", exclude=set() if need_id else {"need_id"}),
            task_facts,
            group_revision,
            {k: str(v) for k, v in context.items()},
        ]
    )
    return where, facts, closed, selection_revision, group_revision


def _receipt(
    row: Mapping[str, Any],
    location: ReturnLocation | None,
    source: Literal["current", "changed", "closed", "expired", "unavailable"],
) -> HandoffReceipt:
    return HandoffReceipt(
        authorization_id=row.get("authorization_id"),
        location=location,
        source=source,
        **{
            k: row[k]
            for k in (
                "reference",
                "kind",
                "expires_at",
                "status",
                "result_revision",
                "asset_id",
                "asset_revision",
            )
        },
    )


async def resolve(svc: Capabilities, owner: str, reference: UUID) -> HandoffReceipt:
    row = await svc.repo.resource_handoff(owner, reference)
    try:
        location, basis, closed, _, _ = await _origin(
            svc,
            owner,
            row["session_id"],
            row["task_id"],
            row["request_id"],
            row["need_id"],
        )
    except (NotFound, Forbidden, TestManagedInKnowlab):
        return _receipt(row, None, "unavailable")
    if row["expires_at"] <= datetime.now(UTC):
        state = "expired"
    elif closed:
        state = "closed"
    elif basis != row["basis_digest"]:
        state = "changed"
    else:
        state = "current"
    return _receipt(row, location, state)


async def issue(svc: Capabilities, owner: str, body: HandoffRequest) -> HandoffReceipt:
    fingerprint = digest(body.model_dump(mode="json"))
    async with svc.repo.transaction():
        prior = await svc.repo.handoff_operation(owner, body.operation_id)
        if prior:
            if prior["request_digest"] != fingerprint:
                raise IdempotencyConflict(
                    "The operation already refers to another request"
                )
            return await resolve(svc, owner, prior["reference"])
        location, basis, closed, revision, group = await _origin(
            svc, owner, body.session_id, body.task_id, body.request_id, body.need_id
        )
        if (
            closed
            or body.selection_revision != revision
            or body.request_revision != group
        ):
            raise StaleStateVersion("Check the original resource request again")
        row = await svc.repo.insert_handoff(
            dict(
                owner=owner,
                operation_id=body.operation_id,
                request_digest=fingerprint,
                kind=body.kind,
                session_id=location.session_id,
                task_id=body.task_id,
                request_id=body.request_id,
                need_id=body.need_id,
                basis_digest=basis,
            )
        )
        return _receipt(row, location, "current")


async def require_open(
    svc: Capabilities, owner: str, reference: UUID | None, kind: Kind
) -> None:
    if reference is None:
        return
    row = await svc.repo.resource_handoff(owner, reference, lock=True)
    if (
        row["kind"] != kind
        or row["status"] != "open"
        or (await resolve(svc, owner, reference)).source != "current"
    ):
        raise StaleStateVersion("Check the original maintenance receipt")


async def cancel(svc: Capabilities, owner: str, reference: UUID) -> HandoffReceipt:
    async with svc.repo.transaction():
        row = await svc.repo.resource_handoff(owner, reference, lock=True)
        if row["status"] == "open":
            await svc.repo.advance_handoff(owner, reference, "open", "cancelled")
        return await resolve(svc, owner, reference)


async def choose(
    svc: Capabilities, owner: str, reference: UUID, body: HandoffChoice
) -> HandoffReceipt:
    async with svc.repo.transaction():
        row = await svc.repo.resource_handoff(owner, reference, lock=True)
        if (
            row["status"] == "completed"
            and str(row["asset_id"]) == str(body.asset_id)
            and row["asset_revision"] == body.revision
        ):
            return await resolve(svc, owner, reference)
        await require_open(svc, owner, reference, row["kind"])
        asset = await svc.repo.capability_asset(owner, str(body.asset_id), lock=True)
        if (
            asset["revision"] != body.revision
            or asset["status"] != "active"
            or external_account(asset)
            or asset["kind"] != ("connection" if row["kind"] == "mcp" else "skill")
        ):
            raise StaleStateVersion("Review the exact installation again")
        await svc.repo.advance_handoff(owner, reference, "open", "completed", asset)
        return await resolve(svc, owner, reference)
