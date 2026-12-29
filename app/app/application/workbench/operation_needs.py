"""A verified model request may open a card. Only its owner may select and continue."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.application.ports.operation_requests import (
    NeedEntry,
    OriginalQuestion,
    PendingNeed,
)
from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.gateway_helpers import check_output
from app.application.workbench.turn_search import operation_ref
from app.domain.workbench.capabilities import SESSION_TOOL_LIMIT, digest
from app.domain.workbench.errors import (
    Forbidden,
    IdempotencyConflict,
    NotFound,
    StaleStateVersion,
)
from app.domain.workbench.message_resources import check_binding
from app.domain.workbench.operation_needs import (
    HELPER,
    MissingOperation,
    OperationDecision,
    OperationNeed,
    OperationNeeds,
    OperationOption,
    OperationStop,
    append_operation,
    choices,
    named_targets,
    normalized,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


def user_controls(session: dict[str, Any]) -> bool:
    return (
        session["kind"] in ("chat", "work")
        and session["wheel"] == "user"
        and not session.get("active_task_id")
        and not session.get("archived_at")
    )


async def _session(
    repo: WorkbenchStore, owner: str, sid: str, *, lock: bool = False
) -> dict[str, Any]:
    session = await repo.get_session(
        sid, owner_actor_id=owner, visible_only=True, for_update=lock
    )
    if session["kind"] not in ("chat", "work") or session.get("archived_at"):
        raise NotFound("Conversation unavailable")
    return session


def _from_page(
    options: list[OperationOption], reference: str, scope: str, selected: dict[str, Any]
) -> list[OperationOption]:
    return [
        v
        for v in options
        if v.selected
        and operation_ref(
            scope,
            selected["revision"],
            v.key,
            v.revision,
            selected["detail"]["operation_pins"][v.key],
        )
        == reference
    ]


async def propose(
    svc: Capabilities,
    sid: str,
    token: str,
    args: dict[str, Any],
    meta: dict[str, Any] | None,
) -> dict[str, Any]:
    demand = MissingOperation.model_validate(args)
    repo = svc.repo
    async with svc.gateway.verified_helper(sid, token, HELPER, args, meta) as (
        selection,
        revision,
        invocation,
    ):
        runtime = selection["runtime"]
        owner = selection["owner_actor_id"]
        session = await _session(repo, owner, sid)
        question = await repo.need_question(owner, sid)
        if (
            not question
            or not user_controls(session)
            or runtime.get("method")
            or runtime.get("formal_probe")
        ):
            raise Forbidden("This request requires an active conversation")
        origin = await repo.accepted_request(owner, question.request_id)
        if (
            not origin
            or origin["operation_id"]
            or origin["finished"]
            or origin["ack_count"] != 1
            or origin["turn_id"] != invocation.turn_id
            or origin["accepted_thread"] != invocation.thread_id
            or origin["capability_scope"] != runtime["scope_id"]
            or question.session_revision != session["state_version"]
            or question.parent
            or (question.resources or {}).get("mode") == "none"
            or (question.temporary and question.resources != runtime.get("message"))
        ):
            raise Forbidden("Verify the current question and its original turn")
        assets = await repo.capability_assets(owner)
        targets = named_targets(assets, demand, question.question)
        options, _ = choices(
            svc.operations,
            assets,
            await repo.personal_mcp_services(owner),
            demand,
            targets,
            selection["detail"],
        )
        if runtime.get("discovery"):
            ref = demand.reference
            if (
                not ref
                or not any(
                    ref in p["operations"] for p in runtime.get("searches", {}).values()
                )
                or not _from_page(options, ref, runtime["scope_id"], selection)
            ):
                raise Forbidden(
                    "Select an operation from this question's search results"
                )
        elif demand.reference:
            raise Forbidden("This is not a search turn")
        live = svc.gateway.runtime_tools(runtime)
        if any(v.key in live and v.selected for v in options):
            result = {"status": "already_available"}
        else:
            fingerprint = digest(
                [
                    normalized(v or "")
                    for v in (
                        demand.operation,
                        demand.service,
                        demand.account,
                        demand.reference,
                    )
                ]
            )
            uid = await repo.register_need(
                owner,
                session,
                question,
                runtime["scope_id"],
                invocation,
                revision,
                demand,
                targets,
                fingerprint,
            )
            if uid:
                await repo.append_event(
                    session_id=sid,
                    kind="tool",
                    event_type="capability/operation_needed",
                    payload={
                        "need_id": str(uid),
                        "request_id": question.request_id,
                        "turn_id": invocation.turn_id,
                    },
                )
            # Never send the account directory, matches or user decisions to the requesting tool.
            result = {"status": "recorded"}
        check_output(revision, result)
        return result


async def origin_hold(
    repo: WorkbenchStore,
    session: dict[str, Any],
    row: NeedEntry,
    question: OriginalQuestion | None,
    *,
    continuing: bool = False,
) -> str | None:
    if not user_controls(session) or session["state_version"] != row.session_revision:
        return "control"
    if (
        not question
        or question.session_revision != row.session_revision
        or session["thread_id"] != row.thread_id
    ):
        return "replaced"
    owner = str(row.owner_actor_id)
    parent = await repo.accepted_request(owner, row.request_id)
    if not parent or parent["operation_id"]:
        return "stopped"
    if (
        parent["turn_id"] != row.turn_id
        or parent["accepted_thread"] != row.thread_id
        or parent["ack_count"] != 1
        or parent["capability_scope"] != row.scope_id
    ):
        return "unconfirmed"
    if continuing:
        latest = await repo.need_question(owner, str(row.session_id))
        if (
            not latest
            or latest.request_id != row.continuation_id
            or latest.parent != str(row.id)
        ):
            return "replaced"
    elif not question.latest:
        return "replaced"
    if (question.resources or {}).get("mode") == "none":
        return "selection"
    if question.temporary and question.resources:
        selected = await repo.capability_selection(owner, str(row.session_id))
        try:
            check_binding(question.resources, selected)
        except (ValueError, StaleStateVersion):
            return "selection"
    if parent["finished"]:
        return await repo.continuation_hold(row)
    if continuing:
        return "unconfirmed"
    return None


async def matches(
    svc: Capabilities, row: NeedEntry, selected: dict[str, Any], *, lock: bool = False
) -> tuple[list[OperationOption], str | None, list[dict[str, Any]]]:
    repo = svc.repo
    owner = str(row.owner_actor_id)
    assets = await repo.capability_assets(owner, lock=lock)
    directory = await repo.personal_mcp_services(owner, lock=lock)
    options, reason = choices(
        svc.operations,
        assets,
        directory,
        MissingOperation.model_validate(row.demand),
        row.named_ids,
        selected["detail"],
    )
    if reference := row.demand.get("reference"):
        options = _from_page(options, reference, row.scope_id, selected)
        reason = None if options else "selection"
    return options, reason, assets


async def _view(
    svc: Capabilities, session: dict[str, Any], row: NeedEntry
) -> OperationNeed:
    repo = svc.repo
    sid = str(row.session_id)
    owner = str(row.owner_actor_id)
    selected = await repo.capability_runtime_by_session(sid)
    status = row.state
    options = []
    reason = row.blocked_reason
    turn = None
    question = await repo.need_question(owner, sid, row.request_id)
    budget = (
        question.assignment.get("platform_budget")
        if question and question.assignment
        else None
    )
    if row.state in ("open", "waiting"):
        reason = await origin_hold(repo, session, row, question)
        if (
            not reason
            and row.state == "open"
            and await repo.decided_need(owner, row.request_id)
        ):
            reason = "another"
        if reason:
            status = (
                "replaced"
                if reason in ("control", "stopped", "replaced", "another")
                else "checking"
            )
        elif not selected or not svc.runtime_url or not budget:
            status, reason = "blocked", "runtime"
        elif row.state == "open":
            options, reason, _ = await matches(svc, row, selected)
            if (
                not (question and question.temporary)
                and len(selected["detail"].get("tools", [])) >= SESSION_TOOL_LIMIT
                and not any(o.selected for o in options)
            ):
                options, reason = [], "capacity"
    elif row.state == "queued":
        from app.application.workbench.session_service import SessionService

        child = (
            await repo.accepted_request(owner, row.continuation_id)
            if row.continuation_id
            else None
        )
        if not child or str(child["session_id"]) != sid:
            status, reason = "checking", "unconfirmed"
        else:
            receipt = SessionService._turn_receipt(child, progress=True)
            turn = receipt["turn_id"]
            state = receipt["status"]
            if row.blocked_reason:
                status = (
                    "cancelled"
                    if row.blocked_reason in ("stopped", "control", "replaced")
                    else "blocked"
                )
            elif child["operation_id"] or state == "cancelled":
                status, reason = "cancelled", "stopped"
            elif state == "verification_required":
                status, reason = "checking", "unconfirmed"
            elif state in ("started", "finished"):
                status = "completed" if state == "finished" else "started"
            elif state != "accepted":
                status = "blocked"
                reason = (
                    "project"
                    if state == "project_hold"
                    else "sandbox"
                    if state == "device_hold"
                    else "model"
                    if state == "version_hold"
                    else "dispatch"
                )
    return OperationNeed.model_validate(
        dict(
            id=row.id,
            request_id=row.request_id,
            turn_id=row.turn_id,
            raised_at=row.raised_at,
            demand=row.demand,
            temporary=bool(question and question.temporary),
            status=status,
            reason=reason,
            revision=selected["revision"] if selected else 0,
            options=options,
            choice=row.choice,
            decision_id=row.decision_id,
            platform_budget=budget,
            continuation_id=row.continuation_id,
            continuation_turn=turn,
            call_ids=await repo.continuation_calls(row, turn)
            if turn and row.choice
            else [],
        )
    )


async def list_for_session(svc: Capabilities, owner: str, sid: str) -> OperationNeeds:
    session = await _session(svc.repo, owner, sid)
    return OperationNeeds(
        session_id=UUID(sid),
        items=[
            await _view(svc, session, row)
            for row in await svc.repo.operation_needs(owner, sid)
        ],
    )


async def decide(
    svc: Capabilities, owner: str, sid: str, uid: UUID, body: OperationDecision
) -> OperationNeed:
    repo = svc.repo
    fingerprint = digest(body.model_dump(mode="json"))
    async with repo.transaction(independent=True):
        session = await _session(repo, owner, sid, lock=True)
        row = await repo.operation_need(owner, sid, uid, lock=True)
        if row.decision_id:
            if (
                row.decision_id != body.decision_id
                or fingerprint != row.decision_digest
            ):
                raise IdempotencyConflict("Check the original selection decision")
            return await _view(svc, session, row)
        question = await repo.need_question(owner, sid, row.request_id)
        if await origin_hold(repo, session, row, question) or await repo.decided_need(
            owner, row.request_id
        ):
            raise StaleStateVersion("The original question is no longer available")
        if body.action == "decline":
            changed = await repo.choose_need(row, body, fingerprint)
        else:
            if (
                not question
                or not question.assignment
                or not svc.runtime_url
                or not body.platform_budget
                or (
                    body.platform_budget.model_dump(mode="json", exclude_none=True)
                    != question.assignment.get("platform_budget")
                    or body.platform_budget.scene != session["kind"]
                )
            ):
                raise StaleStateVersion("Confirm the next round and its spending limit")
            if question.temporary != (body.action == "enable_once"):
                raise StaleStateVersion(
                    "Review whether this addition is for the original question or the session"
                )
            selected = await repo.capability_selection(owner, sid, lock=True)
            if selected["revision"] != body.revision:
                raise StaleStateVersion(
                    "Review the changed selection before adding this operation"
                )
            options, _, assets = await matches(svc, row, selected, lock=True)
            choice = next((v for v in options if v.proof == body.proof), None)
            if not choice:
                raise StaleStateVersion("The account, permissions or operation changed")
            asset = next(a for a in assets if a["id"] == str(choice.connection_id))
            if not question.temporary and not choice.selected:
                detail = append_operation(
                    selected["detail"], choice, asset, svc.operations
                )
                selected = await repo.capability_save_selection(
                    owner, sid, body.revision, detail
                )
            changed = await repo.choose_need(
                row, body, fingerprint, choice=choice, revision=selected["revision"]
            )
        return await _view(svc, session, changed)


async def stop_waiting(
    svc: Capabilities, owner: str, sid: str, uid: UUID, body: OperationStop
) -> OperationNeed:
    """Cancel the wait by its original decision. A queued round has its own stop control."""
    repo = svc.repo
    async with repo.transaction(independent=True):
        session = await _session(repo, owner, sid, lock=True)
        row = await repo.operation_need(owner, sid, uid, lock=True)
        if row.decision_id != body.decision_id or not row.choice:
            raise StaleStateVersion("Check the saved selection")
        if row.state == "waiting":
            await repo.finish_waiting(row, reason="stopped")
            row = await repo.operation_need(owner, sid, uid)
        return await _view(svc, session, row)


class ContinuationWithheld(Exception):
    """A verified pre-send refusal. Never use after invoking the host."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def _pin(
    svc: Capabilities,
    row: NeedEntry,
    selected: dict[str, Any] | None,
    question: OriginalQuestion,
) -> OperationOption:
    if not svc.runtime_url:
        raise ContinuationWithheld("runtime")
    if not selected or selected["revision"] != row.selected_revision:
        raise ContinuationWithheld("selection")
    choice = OperationOption.model_validate(row.choice)
    options, reason, _ = await matches(svc, row, selected, lock=True)
    if not any(
        v.proof == choice.proof
        and v.key == choice.key
        and (v.selected or question.temporary)
        for v in options
    ):
        raise ContinuationWithheld(reason or "operation")
    return choice


async def continuation_selection(
    svc: Capabilities, owner: str, sid: str, selected: dict[str, Any], continuation: str
) -> tuple[dict[str, Any], str | None]:
    """Recreate just the confirmed operation under the session and selection locks."""
    need = await svc.repo.operation_need(owner, sid, continuation)
    question = await svc.repo.need_question(owner, sid, need.request_id)
    if not question or need.state != "queued" or need.blocked_reason or not need.choice:
        raise ContinuationWithheld("not_loaded")
    choice = await _pin(svc, need, selected, question)
    if question.temporary and question.resources:
        check_binding(question.resources, selected)
    asset = await svc.repo.capability_asset(owner, str(choice.connection_id), lock=True)
    detail = append_operation(
        {"skills": [], "purpose": need.demand["reason"], "skill_mode": "explicit"},
        choice,
        asset,
        svc.operations,
    )
    return {**selected, "detail": detail}, choice.key if question.temporary else None


async def _enqueue(
    svc: Capabilities,
    session: dict[str, Any],
    row: NeedEntry,
    question: OriginalQuestion,
) -> None:
    from uuid import uuid4

    from app.application.workbench import collaboration_runtime
    from app.application.workbench.default_agent import Assignment
    from app.application.workbench.session_service import SessionService
    from app.application.workbench.turn_models import RouteWithheld, require_turn_route
    from app.domain.workbench.ai_roles import INTERACTOR
    from app.domain.workbench.errors import WorkbenchError

    repo = svc.repo
    turns = SessionService(repo)
    owner, sid = str(row.owner_actor_id), str(row.session_id)
    try:
        await turns.assert_user_may_drive(sid, owner_actor_id=owner)
        await repo.require_clear_dispatch(sid)
    except WorkbenchError as exc:
        raise ContinuationWithheld("project") from exc
    sandbox = await repo.get_sandbox(
        str(session["sandbox_id"]), owner_actor_id=owner, for_update=True
    )
    if sandbox["status"] not in ("registered", "ready"):
        raise ContinuationWithheld("sandbox")
    try:
        prior = Assignment.model_validate(question.assignment)
        await require_turn_route(repo, session, prior)
        if (
            not prior.platform_budget
            or not prior.model_basis
            or prior.model_source not in ("default", "personal", "turn")
            or not prior.sandbox_revision
            or prior.sandbox_revision != str(sandbox["provision_revision"])
        ):
            raise ContinuationWithheld("model")
        dispatch = (
            collaboration_runtime.runtime.admit_conversation(
                session["agent_target"],
                ai_role=INTERACTOR,
                rules=await repo.collaboration_rules(owner),
            )
            .bind_turn(
                prior.model_connection,
                source=prior.model_source,
                revision=prior.credential_revision,
                basis=prior.model_basis,
                platform_budget=prior.platform_budget,
                sandbox_revision=prior.sandbox_revision,
            )
            .record()
        )
    except (RouteWithheld, WorkbenchError, ValueError) as exc:
        raise ContinuationWithheld("model") from exc
    selected = await repo.capability_selection(owner, sid, lock=True)
    choice = await _pin(svc, row, selected, question)
    # Never copy the user's message or replay the first model response as a prompt.
    text = (
        "The user enabled the missing operation for the original question. Continue only the unfinished "
        "part of the previous question. If its inputs are known and the action has not already "
        "been attempted, call the newly available tool "
        + choice.key
        + " now to submit that action for review. The tool handles access checks and any required "
        "approval. Do not ask for approval in chat. Never retry an uncertain outcome. "
        "A pending approval is not a result. Report only the actual receipt or remaining blocker."
    )
    request_id = str(uuid4())
    await turns.queue_round(
        session,
        owner,
        text,
        request_id,
        dispatch,
        "followup",
        digest([str(row.id), row.decision_digest, request_id]),
        operation_need=str(row.id),
    )
    await repo.finish_waiting(row, request=request_id)


async def schedule(svc: Capabilities, item: PendingNeed) -> None:
    repo = svc.repo
    owner, sid = str(item.owner_actor_id), str(item.session_id)
    async with repo.transaction(independent=True):
        session = await repo.get_session(sid, owner_actor_id=owner, for_update=True)
        row = await repo.operation_need(owner, sid, item.id, lock=True)
        if row.state != "waiting":
            return
        question = await repo.need_question(owner, sid, row.request_id)
        reason = await origin_hold(repo, session, row, question)
        if reason or question is None:
            await repo.finish_waiting(row, reason=reason or "replaced")
            return
        origin = await repo.accepted_request(owner, row.request_id)
        if not origin or not origin["finished"]:
            return
        try:
            await _enqueue(svc, session, row, question)
        except ContinuationWithheld as exc:
            await repo.finish_waiting(row, reason=exc.reason)


async def require_prepared(
    svc: Capabilities,
    session: dict[str, Any],
    payload: dict[str, Any],
    scope: str | None,
) -> None:
    owner = str(session["owner_actor_id"])
    sid = str(session["id"])
    repo = svc.repo
    row = await repo.operation_need(owner, sid, payload["operation_need"], lock=True)
    if (
        row.state != "queued"
        or row.blocked_reason
        or row.continuation_id != payload["request_id"]
    ):
        raise ContinuationWithheld("replaced")
    question = await repo.need_question(owner, sid, row.request_id)
    reason = await origin_hold(repo, session, row, question, continuing=True)
    if reason or not question:
        raise ContinuationWithheld(reason or "replaced")
    selected = await repo.capability_selection(owner, sid, lock=True)
    choice = await _pin(svc, row, selected, question)
    runtime = selected["runtime"]
    if (
        not scope
        or runtime.get("scope_id") != scope
        or runtime.get("status") != "prepared"
        or runtime.get("selection_revision") != row.selected_revision
        or set(svc.gateway.runtime_tools(runtime)) != {choice.key}
        or runtime.get("temporary_operation")
        != (choice.key if question.temporary else None)
        or runtime.get("packages")
        or runtime.get("method")
        or runtime["tools"][choice.key].get("revision") != choice.revision
    ):
        raise ContinuationWithheld("not_loaded")
