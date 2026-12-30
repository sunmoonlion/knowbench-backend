"""Bind either business decision route to the same locked action and question."""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.ledger import Ledger
from app.application.workbench.tool_registry import registered_call
from app.domain.workbench.call_approval import action_digest
from app.domain.workbench.capabilities import ActionDecision, CapabilityError, tool_key
from app.domain.workbench.errors import Forbidden, InteractionRejected
from app.domain.workbench.models import InteractionPrompt
from app.domain.workbench.native_approval import approval_options, business_subject
from app.domain.workbench.script_pricing import script_preview_matches
from app.domain.workbench.skill_execution import public_call
from app.domain.workbench.states import WaitingReason
from app.domain.workbench.tokens import token_hash
from app.domain.workbench.tool_operations import OperationCatalog, reviewed_zero_cost

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


def require_action_context(
    session: dict[str, Any],
    selected: dict[str, Any] | None,
    connection: dict[str, Any],
    call: dict[str, Any],
    intent: dict[str, Any],
) -> str:
    """Review and dispatch must refer to the same selection, account and live turn."""
    if not intent.get("operation"):
        raise CapabilityError("Operation policy changed; request approval again")
    if action_digest(intent) != call["digest"]:
        raise Forbidden("The approved action content changed")
    key = tool_key(connection["id"], intent["tool"]["name"])
    if (
        not selected
        or not intent.get("invocation")
        or intent["invocation"]["session_id"] != call["session_id"]
        or intent["invocation"]["thread_id"] != session.get("thread_id")
        or intent["invocation"]["turn_id"] != selected["runtime"].get("turn_id")
        or connection["status"] != "active"
        or connection["revision"] != intent["revision"]
        or key not in selected["runtime"].get("tools", {})
        or selected["revision"] != intent["selection_revision"]
        or selected["runtime"].get("token_hash") != intent["runtime"]
        or selected["runtime"].get("aborted")
        or (
            intent.get("method")
            and intent["method"]["task_id"] != str(session.get("active_task_id"))
        )
        or (
            intent.get("method")
            and selected["runtime"].get("status") not in ("prepared", "applied")
        )
        or datetime.fromisoformat(
            selected["runtime"].get("expires_at", "1970-01-01T00:00:00+00:00")
        )
        <= datetime.now(UTC)
    ):
        raise CapabilityError("Authorization changed; request the operation again")
    if intent.get("view_basis"):
        from app.application.workbench.lookup_views import require_current

        require_current(selected["runtime"], intent)
    return key


async def calls_for_review(
    svc: Capabilities,
    owner: str,
    session: dict[str, Any],
    calls: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Hide stale approvals without changing the original question or its reply."""
    from app.application.workbench.turn_programs import approvable

    repo: WorkbenchStore = svc.repo
    views = [public_call(call) for call in calls]
    pending = []
    for call, view in zip(calls, views, strict=True):
        decision = view.get("business_decision")
        if (
            view["status"] == "awaiting_approval"
            and decision
            and decision["status"] == "pending"
            and (
                call["detail"].get("program_turn")
                or (view["detail"].get("approval") and call["connection_id"])
            )
        ):
            pending.append((call, decision))
    if not pending:
        return views
    selected = await repo.capability_runtime_by_session(str(session["id"]))
    ids = sorted({c["connection_id"] for c, _ in pending if c["connection_id"]})
    assets = (
        {a["id"]: a for a in await repo.capability_assets(owner, asset_ids=ids)}
        if ids
        else {}
    )
    for call, decision in pending:
        if call["detail"].get("program_turn"):
            current = await approvable(svc, owner, call, session, selected)
        else:
            current = _operation_current(
                session,
                selected,
                svc.operations,
                assets.get(call["connection_id"]),
                call,
            )
        if not current:
            decision["options"] = [v for v in decision["options"] if v == "decline"]
    return views


def _operation_current(
    session: dict[str, Any],
    selected: dict[str, Any] | None,
    operations: OperationCatalog,
    asset: dict[str, Any] | None,
    call: dict[str, Any],
) -> bool:
    intent = call["detail"]
    if not asset or asset["id"] != call["source_asset_id"]:
        return False
    try:
        require_action_context(session, selected, asset, call, intent)
        policy = operations.require(registered_call(asset, intent))
        policy.require_location(asset["detail"])
    except (CapabilityError, Forbidden):
        return False
    return policy.policy_digest == intent["operation"].get("policy_digest")


def matches_business_request(it: dict, call: dict, token: str) -> bool:
    """Both the approval card and the locked write refer to the same call."""
    prompt = it["prompt"] or {}
    subject = prompt.get("subject") or {}
    return not (
        str(it["id"]) != str(call.get("interaction_id"))
        or it["kind"] != "tool_approval"
        or it["audience"] != "owner"
        or not business_subject(subject)
        or subject.get("capability_call_id") != str(call["id"])
        or str(it["session_id"]) != str(call["session_id"])
        or any(
            str(it.get(key))
            != str(None if call["detail"].get("program_turn") else call.get(key))
            for key in ("task_id", "attempt_id")
        )
        or it["subject_digest"] != call["digest"]
        or token_hash(token) != it["token_hash"]
    )


async def business_response(
    repo: WorkbenchStore, owner: str, call: dict, body: ActionDecision
) -> dict | None:
    """The caller holds the original call lock. None means read the existing receipt only."""
    iid = call.get("interaction_id")
    if (
        not iid
        or body.subject_digest != call["digest"]
        or (body.interaction_id is not None and str(body.interaction_id) != str(iid))
    ):
        raise Forbidden("Approval does not match the operation")
    it = await repo.get_interaction(str(iid), owner_actor_id=owner, for_update=True)
    if not matches_business_request(it, call, body.token) or (
        body.target_state_version is not None
        and body.target_state_version != it["target_state_version"]
    ):
        raise Forbidden("Approval no longer identifies this business request")
    accepted = body.decision == "accept"
    selected = "accept_read_scope" if body.remember_read else body.decision
    if body.remember_read and (
        not accepted or not call["detail"].get("read_offer_key")
    ):
        raise CapabilityError("This action only accepts an exact once-only decision")
    offered = {option["value"] for option in approval_options(it)}
    if selected not in offered:
        raise InteractionRejected("This decision was not offered")
    if it["status"] == "cancelled":
        raise CapabilityError("This business approval was closed without a decision")
    if call["status"] != "awaiting_approval":
        if it["status"] == "consumed" and str(it["responded_by"]) != owner:
            raise Forbidden("The recipient of this approval changed")
        if it["status"] == "consumed":
            previous = it["response"] or {}
            if (
                body.answer_id
                and previous.get("answer_id") == str(body.answer_id)
                and (
                    previous.get("decision") != body.decision
                    or bool(previous.get("remember_read")) != body.remember_read
                )
            ):
                raise InteractionRejected(
                    "An answer identifier cannot change its decision"
                )
        return None
    if (
        accepted
        and call["detail"].get("execution_kind") == "formal_script"
        and not script_preview_matches(it["prompt"]["subject"], call["detail"])
    ):
        raise Forbidden("Review the current program, arguments, transfer and price")
    if it["status"] != "pending":
        raise CapabilityError("This approval is no longer awaiting a decision")
    return {
        "decision": body.decision,
        **({"remember_read": True} if body.remember_read else {}),
        "answer_id": str(body.answer_id or iid),
    }


async def record_approval(
    repo: WorkbenchStore,
    session_id: str,
    binding: dict[str, Any] | None,
    prompt: InteractionPrompt,
    identity: str,
) -> tuple[str, str]:
    ttl = timedelta(minutes=15)
    if binding:
        opened = await Ledger(repo).open_interaction(
            binding["task_id"],
            attempt_id=binding["attempt_id"],
            kind="tool_approval",
            prompt=prompt,
            subject_digest=identity,
            waiting_reason=WaitingReason.APPROVAL,
            ttl=ttl,
        )
        return opened["interaction_id"], opened["token"]

    token = secrets.token_urlsafe(32)
    content = prompt.model_dump()
    iid = await repo.insert_interaction(
        session_id=session_id,
        task_id=None,
        attempt_id=None,
        kind="tool_approval",
        prompt=content,
        subject_digest=identity,
        token=token,
        target_state_version=None,
        expires_at=datetime.now(UTC) + ttl,
    )
    await repo.append_event(
        session_id=session_id,
        kind="approval",
        event_type="interaction/opened",
        payload={
            "interaction_id": iid,
            "kind": "tool_approval",
            "token": token,
            "subject_digest": identity,
            "subject": prompt.subject,
            "prompt": content,
        },
    )
    return iid, token


async def consume_approval(
    repo: WorkbenchStore,
    owner: str,
    call: dict[str, Any],
    body: ActionDecision,
    response: dict[str, Any],
) -> dict[str, Any]:
    """Consume the locked decision after the caller has rechecked its authority."""
    return await Ledger(repo).respond_interaction(
        call["interaction_id"],
        token=body.token,
        response=response,
        target_state_version=body.target_state_version,
        owner_actor_id=owner,
        subject_digest=body.subject_digest,
    )


def tool_subject(call_id: str, intent: dict[str, Any]) -> dict[str, Any]:
    """Show the same approved arguments and operation scope for each managed tool."""
    subject = {
        "approval_kind": "business",
        "capability_call_id": call_id,
        "connection": intent["connection_name"],
        "account": intent["account_label"],
        "purpose": intent["purpose"],
        "tool": intent["tool"]["name"],
        "arguments": intent["arguments"],
    }
    if operation := intent.get("operation"):
        subject["operation"] = {
            key: operation[key]
            for key in ("capability_ref", "version", "operation", "effect", "resources")
        }
    return subject


def tool_choices(*, offer_read: bool = False) -> list[dict[str, str]]:
    choices = [{"value": "accept", "label": "仅允许这次"}]
    if offer_read:
        choices.append(
            {"value": "accept_read_scope", "label": "在所示范围和期限内允许重复读取"}
        )
    choices.append({"value": "decline", "label": "拒绝"})
    return choices


def action_prompt(call_id: str, intent: dict[str, Any]) -> InteractionPrompt:
    operation = intent.get("operation", {})
    return InteractionPrompt(
        title="确认运行技能脚本"
        if intent.get("execution_kind") == "skill_script"
        else "确认外部工具操作",
        question="请核对技能、脚本和输入。本次在隔离云端容器执行，不读取本地项目、不连接网络。"
        if intent.get("execution_kind") == "skill_script"
        else "请核对账号、操作和完整参数。连接成功并不表示批准本次操作。",
        options=tool_choices(offer_read=bool(intent.get("read_offer_key"))),
        subject={
            **tool_subject(call_id, intent),
            "threadId": intent["invocation"]["thread_id"],
            "turnId": intent["invocation"]["turn_id"],
            **(
                {"read_until": intent["read_offer_until"]}
                if intent.get("read_offer_key")
                else {}
            ),
            **(
                {"attachments": operation["attachments"]}
                if "attachments" in operation
                else {}
            ),
            **(
                {
                    "data_transfer": operation["data_transfer"],
                    "verified_zero_cost": reviewed_zero_cost(
                        operation.get("formal_execution_cost")
                    ),
                }
                if "data_transfer" in operation
                else {}
            ),
            "connection_revision": intent["revision"],
        },
    )
