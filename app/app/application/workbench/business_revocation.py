"""List and withdraw owner decisions. Only commit and dispatch lock the same execution."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.application.workbench.business_actions import (
    REVOKED,
    approval_deadline,
    withdrawn,
)
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.formal_execution import (
    expanded_plan,
    host_snapshot,
    plan_slot,
)
from app.domain.workbench.formal_host import host_call_key
from app.domain.workbench.formal_method_generated import ToolProcedure
from app.domain.workbench.match_requirements import digest
from app.domain.workbench.ordinary_expert import (
    ORDINARY_SOURCE,
    ConsumerPlan,
    decision_ref,
)
from app.domain.workbench.states import TASK_TERMINAL

DecisionId = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["selected", "remaining"]
    decision_ids: tuple[DecisionId, ...] = Field(default=(), max_length=1000)

    @model_validator(mode="after")
    def verify_selection(self):
        if (self.scope == "selected") != bool(self.decision_ids) or len(
            set(self.decision_ids)
        ) != len(self.decision_ids):
            raise ValueError(
                "Select distinct original approvals or all remaining approvals"
            )
        return self


class Withdrawal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    decision_ids: tuple[DecisionId, ...] = Field(max_length=1000)
    snapshot: DecisionId
    revision: int = Field(strict=True, gt=0)
    preview_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")


def _receipt(owner, task_id, body):
    return digest(["business-approval-revocation/v1", str(owner), str(task_id), body])


def _status(task, action, ref, call, revoked):
    if call and not (
        call["status"] == "pending_dispatch"
        and ref
        and not call.get("interaction_id")
        and call["detail"].get("envelope_approval_ref") == ref
    ):
        return call["status"]
    if ref in revoked:
        return "revoked"
    if task.get("cancel_requested_at") or task["state"] in TASK_TERMINAL:
        return "closed"
    if not action or not action.approved:
        return "deferred"
    return "approved"


async def _items(repo, owner, task, plan):
    graph = expanded_plan(plan)
    task_id = str(task["id"])
    # Session call lists are paginated. Only the complete original ledger is authoritative.
    calls = {
        c["call_key"]: c
        for c in await repo.list_task_calls(owner, task_id)
        if c["origin"] == "managed" and c["kind"] == "tool"
    }
    revoked = await withdrawn(repo, task_id)
    expired = approval_deadline(task, plan) <= datetime.now(UTC)
    items = []
    for node in graph.leaf_nodes:
        procedure = node.definition.procedure
        if not isinstance(procedure, ToolProcedure):
            raise StaleStateVersion("Unexpected operation in this plan")
        slot = plan_slot(node.path, nested=graph.depth > 2)
        action = plan.business_actions.get(slot)
        ref = decision_ref(task, action) if action and action.approved else None
        call = calls.get(host_call_key(task_id, slot))
        status = _status(task, action, ref, call, revoked)
        if status == "approved" and expired:
            status = "expired"
        items.append(
            {
                "path": list(node.path),
                "title": node.definition.capability_declaration.title,
                "operation": action.operation
                if action
                else procedure.implementation.entry,
                "decision_id": ref,
                "status": status,
                "withdrawn": ref in revoked,
                "call_id": str(call["id"]) if call else None,
            }
        )
    return items


def preview(owner, task, plan, items, selection):
    lookup = {item["decision_id"]: item for item in items if item["decision_id"]}
    if not set(selection.decision_ids) <= lookup.keys():
        raise StaleStateVersion("Approval does not belong to this execution")
    requested = set(selection.decision_ids)
    visible = [
        row
        for key, row in lookup.items()
        if (key in requested or selection.scope == "remaining")
        and row["status"] == "approved"
    ]
    body = {
        "request_id": str(uuid4()),
        "revision": plan.preparation_revision,
        "snapshot": task["pack_digest"],
        "decision_ids": [item["decision_id"] for item in visible],
    }
    return {
        "items": visible,
        "excluded": [
            lookup[k]
            for k in selection.decision_ids
            if lookup[k]["status"] != "approved"
        ],
        "in_progress": sum(item["status"] == "dispatching" for item in items),
        "unknown": sum(item["status"] == "unknown" for item in items),
        "completed": sum(item["status"] == "succeeded" for item in items),
        "confirmation": {**body, "preview_digest": _receipt(owner, task["id"], body)},
    }


def reconcile(targets, items):
    current = {
        item["decision_id"]: item["status"] for item in items if item["decision_id"]
    }
    results = []
    for key in targets:
        status = current.get(key, "replaced")
        results.append(
            {
                "decision_id": key,
                "revoked": status == "approved",
                "status": "withdrawn" if status == "approved" else status,
            }
        )
    return results


async def business_approvals(
    repo, owner, task_id, *, selection=None, confirmation=None
):
    async with repo.transaction():
        task = await repo.get_task(
            task_id, owner_actor_id=owner, for_update=confirmation is not None
        )
        if task.get("pack_source") != ORDINARY_SOURCE:
            if selection or confirmation:
                raise NotFound("No ordinary approvals for this task")
            return {"items": []}
        if confirmation:
            body = confirmation.model_dump(mode="json", exclude={"preview_digest"})
            if _receipt(owner, task_id, body) != confirmation.preview_digest or len(
                set(confirmation.decision_ids)
            ) != len(confirmation.decision_ids):
                raise StaleStateVersion(
                    "Use the original approval preview for this execution"
                )
            for event in await repo.list_task_events(task_id, types=(REVOKED,)):
                prior = event["payload"]
                if prior["request_id"] == body["request_id"]:
                    if prior["preview_digest"] != confirmation.preview_digest:
                        raise IdempotencyConflict(
                            "This withdrawal has a different scope"
                        )
                    return prior
        try:
            plan = host_snapshot(task)
        except ValueError as exc:
            raise StaleStateVersion("The confirmed execution has changed") from exc
        if not isinstance(plan, ConsumerPlan):
            raise NotFound("No ordinary approvals for this task")
        items = await _items(repo, owner, task, plan)
        if selection:
            return preview(owner, task, plan, items, selection)
        if not confirmation:
            return {"items": items}
        same_version = (
            task["pack_digest"] == confirmation.snapshot
            and plan.preparation_revision == confirmation.revision
        )
        results = reconcile(confirmation.decision_ids, items if same_version else [])
        receipt = {
            "request_id": body["request_id"],
            "snapshot": confirmation.snapshot,
            "revision": confirmation.revision,
            "preview_digest": confirmation.preview_digest,
            "actor_id": str(owner),
            "results": results,
            "revoked_count": sum(row["revoked"] for row in results),
        }
        await repo.append_event(
            session_id=str(task["session_id"]),
            task_id=str(task_id),
            kind="task",
            event_type=REVOKED,
            payload=receipt,
        )
        return receipt
