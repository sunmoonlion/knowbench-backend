"""Per-path business choices for an ordinary, confirmed host execution."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.formal_execution import expanded_plan, plan_slot
from app.domain.workbench.formal_method_generated import (
    FormalMethodDefinition,
    ToolProcedure,
)
from app.domain.workbench.formal_method_plan_generated import ExpandedPlan, PlanNode
from app.domain.workbench.match_requirements import digest
from app.domain.workbench.method_authorization import (
    METHOD_SCOPE_HOURS,
    covers_requirement,
)
from app.domain.workbench.ordinary_expert import (
    BusinessAction,
    ConsumerPlan,
    decision_ref,
)


def _rules(
    root: FormalMethodDefinition, graph: ExpandedPlan, leaf: PlanNode, operation: str
) -> list[list[dict[str, Any]]] | None:
    """Permission identifiers may change across the chain. Compare the actual scopes."""
    # A reviewed form grants a single interactive lookup. Even a method-wide
    # read agreement cannot preapprove the operator's next window or submission.
    procedure = leaf.definition.procedure
    if not isinstance(procedure, ToolProcedure) or procedure.implementation.lookup:
        return None
    (need,) = leaf.definition.access_requirements
    ancestors = [
        root,
        *(n.definition for n in graph.nodes if leaf.path[: len(n.path)] == n.path),
    ]
    rules = []
    for definition in ancestors:
        matches = {
            r.requirement_id
            for r in definition.access_requirements
            if covers_requirement(r, need)
        }
        current = [
            r
            for r in definition.what_requires_approval
            if r.requirement_id in matches and operation in r.operations
        ]
        if not current or any(r.scope != "envelope" for r in current):
            return None
        rules.append([r.model_dump(mode="json") for r in current])
    return rules


def _scope(
    leaf, rules, source_digest, arguments, operation, requirement, material, connection
):
    # No position, account name or permission label alone identifies the operation.
    return digest(
        [
            list(leaf.path),
            leaf.reference.model_dump(mode="json"),
            rules,
            source_digest,
            arguments,
            operation,
            requirement,
            material,
            connection,
        ]
    )


def _identity(owner, match, revision, scope_id):
    return digest([str(owner), str(match), revision, scope_id])


def offer_actions(owner, task, definition, graph, preview, sources):
    if not graph:
        return
    preview["business_approval_hours"] = preview.get("scope_hours", METHOD_SCOPE_HOURS)
    for node, step in zip(graph.leaf_nodes, preview["steps"], strict=True):
        values, policy = step.pop("_approval_inputs")
        impl = node.definition.procedure.implementation
        operation = policy.operation if policy else impl.entry
        effect = policy.effect if policy else "unknown"
        scope = digest([step["path"], step["reference"], operation])
        reason = "unresolved"
        source = sources.get(node.path)
        if (
            policy
            and (impl.kind, effect)
            not in {
                ("mcp", "read"),
                ("service_function", "read"),
                ("skill_script", "execute"),
                ("registered_script", "execute"),
            }
            or impl.kind.endswith("_instruction")
        ):
            reason = "platform"
        elif policy and source and len(node.definition.access_requirements) == 1:
            rules = _rules(definition, graph, node, operation)
            if not rules:
                reason = "per_action"
            elif (
                not step["from_outputs"]
                and not preview["dispatch_gap"]
                and all(
                    key in values or (not slot.required and slot.on_missing == "omit")
                    for key, slot in node.definition.procedure.inputs.items()
                )
            ):
                try:
                    resolved = policy.resolve(values)
                except CapabilityError:
                    pass
                else:
                    quote = step["quote"]
                    connection = None
                    if impl.kind == "mcp":
                        connection = [str(quote["asset_id"]), quote["revision"]]
                    scope = _scope(
                        node,
                        rules,
                        source.fingerprint(),
                        values,
                        resolved,
                        node.definition.access_requirements[0].model_dump(mode="json"),
                        step.get("material"),
                        connection,
                    )
                    reason = "eligible"
                    step["approval_arguments"] = values
        step["business_approval"] = {
            "action_id": _identity(owner, task["id"], preview["revision"], scope),
            "scope_id": scope,
            "operation": operation,
            "effect": effect,
            "reason": reason,
        }


def decisions(preview, nested, selected):
    choices = set(selected)
    items = {}
    for step in preview["steps"]:
        action = BusinessAction.model_validate(step["business_approval"])
        if action.action_id in choices and action.reason == "eligible":
            choices.remove(action.action_id)
            action = action.model_copy(update={"approved": True})
        items[plan_slot(tuple(step["path"]), nested=nested)] = action
    if choices:
        raise StaleStateVersion("An action is not eligible in this preview")
    return items


def matching_action(snapshot, context):
    if not isinstance(snapshot, ConsumerPlan) or context.artifact_read is not None:
        return None
    intent = context.intent
    host = intent.get("formal_host") or {}
    slot = host.get("slot")
    if not isinstance(slot, str):
        return None
    action = snapshot.business_actions.get(slot)
    if not action or not action.approved or action.reason != "eligible":
        return None
    operation = context.operation
    kind = intent.get("execution_kind")
    if (
        (kind, operation.get("effect"))
        not in {
            ("formal_mcp", "read"),
            ("formal_function", "read"),
            ("formal_script", "execute"),
        }
        or operation.get("operation") != action.operation
        or operation.get("effect") != action.effect
    ):
        return None
    graph = expanded_plan(snapshot)
    leaf = next(
        (
            node
            for node in graph.leaf_nodes
            if plan_slot(node.path, nested=graph.depth > 2) == slot
        ),
        None,
    )
    if leaf is None or len(leaf.definition.access_requirements) != 1:
        return None
    rules = _rules(snapshot.draft.definition, graph, leaf, action.operation)
    if not rules:
        return None
    pin = snapshot.materials.get(slot)
    if pin and intent.get("material_sha256") != pin.sha256:
        return None
    connection = (
        [str(intent["connection_id"]), intent["revision"]]
        if kind == "formal_mcp"
        else None
    )
    scope = _scope(
        leaf,
        rules,
        host["source_digest"],
        intent["arguments"],
        operation,
        context.access["requirement"],
        pin.model_dump(mode="json") if pin else None,
        connection,
    )
    if action.scope_id != scope or action.action_id != _identity(
        context.task["owner_actor_id"],
        snapshot.match_task_id,
        snapshot.preparation_revision,
        scope,
    ):
        return None
    return action


REVOKED = "task/business_approvals_revoked"


async def withdrawn(repo, task_id):
    events = await repo.list_task_events(task_id, types=(REVOKED,))
    return {
        item["decision_id"]
        for event in events
        for item in event["payload"]["results"]
        if item["revoked"]
    }


def approval_deadline(task, plan):
    """All leaves share the original confirmation clock, including after a restart."""
    created = task["created_at"]
    if isinstance(created, str):
        created = datetime.fromisoformat(created)
    return created + timedelta(hours=plan.scope_hours or METHOD_SCOPE_HOURS)


async def dispatch_decision(repo, snapshot, context):
    if not isinstance(snapshot, ConsumerPlan):
        return None, "platform"
    slot = context.intent["formal_host"]["slot"]
    action = snapshot.business_actions.get(slot)
    if not action:
        return None, "unverified"
    if not action.approved:
        return None, "deferred" if action.reason == "eligible" else action.reason
    ref = decision_ref(context.task, action)
    if ref in await withdrawn(repo, str(context.task["id"])):
        return None, "revoked"
    if approval_deadline(context.task, snapshot) <= datetime.now(UTC):
        return None, "out_of_scope"
    if matching_action(snapshot, context) is None:
        return None, "out_of_scope"
    return ref, None


def decision_basis(snapshot, context):
    """Only the applicable rule and impact are visible, never the method's source."""
    if not isinstance(snapshot, ConsumerPlan):
        return {}
    slot = context.intent["formal_host"]["slot"]
    action = snapshot.business_actions.get(slot)
    graph = expanded_plan(snapshot)
    node = graph.leaf_nodes[int(context.task["current_step"])]
    operation = context.operation["operation"]
    early = len(node.definition.access_requirements) == 1 and bool(
        _rules(snapshot.draft.definition, graph, node, operation)
    )
    return {
        "method_basis": {
            "path": list(node.path),
            "version": node.reference.version,
            "revision": snapshot.preparation_revision,
            "method_scope": "envelope" if early else "per_action",
            "approved": action.approved if action else None,
            "decline_impact": "end_execution",
        }
    }
