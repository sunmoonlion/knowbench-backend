"""Bind either business decision route to the same locked action and question."""

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import ActionDecision, CapabilityError
from app.domain.workbench.errors import Forbidden, InteractionRejected
from app.domain.workbench.native_approval import approval_options, business_subject
from app.domain.workbench.script_pricing import script_preview_matches
from app.domain.workbench.tokens import token_hash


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
