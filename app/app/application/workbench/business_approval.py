"""Bind either business decision route to the same locked action and question."""

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.tool_registry import registered_call
from app.domain.workbench.capabilities import ActionDecision, CapabilityError
from app.domain.workbench.errors import Forbidden, InteractionRejected
from app.domain.workbench.native_approval import approval_options, business_subject
from app.domain.workbench.script_pricing import script_preview_matches
from app.domain.workbench.skill_execution import public_call
from app.domain.workbench.tokens import token_hash


async def calls_for_review(repo: WorkbenchStore, owner: str, operations, calls):
    """Hide stale approvals without changing the original question or its reply."""
    views = [public_call(call) for call in calls]
    pending = []
    for call, view in zip(calls, views, strict=True):
        op = call["detail"].get("operation") or {}
        decision = view.get("business_decision")
        if (
            view["status"] == "awaiting_approval"
            and decision
            and decision["status"] == "pending"
            and (op.get("local") or op.get("browser"))
        ):
            pending.append((call, decision))
    if not pending:
        return views
    ids = sorted({c["connection_id"] for c, _ in pending if c["connection_id"]})
    assets = {a["id"]: a for a in await repo.capability_assets(owner, asset_ids=ids)}
    for call, decision in pending:
        asset = assets.get(call["connection_id"])
        if not _lookup_current(operations, asset, call):
            decision["options"] = [v for v in decision["options"] if v == "decline"]
    return views


def _lookup_current(operations, asset, call):
    intent = call["detail"]
    if (
        not asset
        or asset["status"] != "active"
        or asset["revision"] != intent["revision"]
        or asset["id"] != call["source_asset_id"]
    ):
        return False
    try:
        policy = operations.require(registered_call(asset, intent))
        policy.require_location(asset["detail"])
    except CapabilityError:
        return False
    return policy.policy_digest == intent["operation"]["policy_digest"]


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
        or any(
            str(it.get(key)) != str(call.get(key))
            for key in ("session_id", "task_id", "attempt_id")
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
