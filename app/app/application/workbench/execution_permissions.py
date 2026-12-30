"""Bind one owner's execution consent to each frozen path, independently of approvals."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.formal_execution import (
    expanded_plan,
    plan_slot,
)
from app.domain.workbench.formal_method_generated import ReviewPhaseStep
from app.domain.workbench.formal_recursive import PlanIndex
from app.domain.workbench.match_requirements import digest as fingerprint
from app.domain.workbench.method_authorization import METHOD_SCOPE_HOURS
from app.domain.workbench.resource_permissions import ResourceRequest


def offer_scopes(owner, preview, sources):
    preview["resource_hours"] = METHOD_SCOPE_HOURS
    for step in preview["steps"]:
        args, _ = step["_approval_inputs"]
        source = sources.get(tuple(step["path"]))
        # The scope survives only an identical data flow, installation and policy.
        step["resource_id"] = fingerprint(
            [
                str(owner),
                preview["task_id"],
                preview["reference"],
                step["path"],
                step["reference"],
                step["permissions"],
                step.get("material"),
                step["quote"],
                source.fingerprint() if source else None,
                args,
                step["from_outputs"],
            ]
        )


def confirm_scopes(preview, nested, selected):
    choices = {s.scope_id: s for s in selected}
    needed = {step["resource_id"] for step in preview["steps"]}
    if not needed or choices.keys() != needed or len(choices) != len(preview["steps"]):
        raise StaleStateVersion("Confirm the required resources for every step")
    now = datetime.now(UTC)
    if any(s.deadline(now) <= now for s in selected):
        raise StaleStateVersion("A selected resource permission expired")
    return {
        plan_slot(tuple(step["path"]), nested=nested): choices[step["resource_id"]]
        for step in preview["steps"]
    }


def start_time(task):
    start = task["created_at"]
    return datetime.fromisoformat(start) if isinstance(start, str) else start


def context_key(task, scope):
    return digest([str(task["id"]), task["pack_digest"], scope.scope_id])


def scope_slot(plan, index):
    graph = PlanIndex(plan)
    step = graph.leaves[index].step
    if isinstance(step, ReviewPhaseStep) and step.iteration:
        return step.template
    return graph.slot(index)


def current_permission(task, plan, scope, prior, now):
    start = start_time(task)
    deadline = scope.deadline(start)
    if prior:
        if prior["action"] == "withdraw":
            return "withdrawn", deadline
        if prior["action"] == "refuse":
            return "refused", deadline
        key = context_key(task, scope)
        if prior["authorized"].get(key) != [scope.scope_id]:
            return "unverified", deadline
        deadline = datetime.fromisoformat(prior["deadlines"][key])
    if plan.scope_hours:
        deadline = min(deadline, start + timedelta(hours=plan.scope_hours))
    return ("expired" if deadline <= now else "active"), deadline


async def _resolve(repo, owner, task, plan):
    # The host holds the task lock here, including at the adapter send boundary.
    slot = scope_slot(plan, int(task["current_step"]))
    scope = plan.resources.get(slot)
    if not scope:
        raise CapabilityError("Missing execution permission for this step")
    key = context_key(task, scope)
    rows = await repo.resource_decisions(owner, str(task["id"]))
    prior = next(
        (row["receipt"] for row in reversed(rows) if key in row["bindings"]), None
    )
    status, deadline = current_permission(task, plan, scope, prior, datetime.now(UTC))
    return key, slot, status, deadline


async def check_scope(repo, owner, task, plan) -> datetime:
    _, _, status, deadline = await _resolve(repo, owner, task, plan)
    if status != "active":
        raise CapabilityError("Execution permission is no longer active")
    return deadline


async def wait_for_scope(repo, owner, task, plan):
    key, slot, status, _ = await _resolve(repo, owner, task, plan)
    if status == "active":
        return False
    from app.application.workbench.resource_waits import hold_permission

    await hold_permission(
        repo,
        str(task["id"]),
        key,
        slot,
        request_id=digest(["execution", key]),
        revoked=status == "withdrawn",
        refused=status == "refused",
    )
    return True


def renew_permission(body, scope, group, now):
    if body.choice and (
        body.choice.tools or body.choice.skills or body.choice.delegations
    ):
        raise CapabilityError("The original account and permission cannot be replaced")
    deadline = body.expires_at or group.deadline
    if not now < deadline <= group.deadline:
        raise CapabilityError("Invalid resource deadline")
    return {
        "execution": str(scope["execution"]),
        "bindings": [],
        "authorization": {
            "expires_at": deadline.isoformat(),
            "grants": [scope["scope_id"]],
        },
    }, deadline


async def execution_grants(
    repo, owner, task, calls, last, now, closed
) -> AsyncIterator[tuple[ResourceRequest, dict]]:
    """Show the confirmed path before its first call and after approval without double-counting."""
    from collections import Counter
    from uuid import UUID, uuid5

    from app.domain.workbench.formal_execution import host_snapshot, recursive_plan
    from app.domain.workbench.method_authorization import MethodAuthorization
    from app.domain.workbench.ordinary_expert import ConsumerPlan
    from app.domain.workbench.resource_permissions import (
        Action,
        ResourcePath,
    )

    plan = host_snapshot(task)
    if not isinstance(plan, ConsumerPlan):
        raise CapabilityError("Expected a confirmed ordinary execution")
    start = start_time(task)
    task_id = UUID(str(task["id"]))
    cursor = int(task["current_step"])
    slots = {}
    nodes = expanded_plan(plan).leaf_nodes
    nested = recursive_plan(plan)
    for index, node in enumerate(nodes):
        slot = plan_slot(node.path, nested=nested)
        key = (
            node.step.template
            if isinstance(node.step, ReviewPhaseStep) and node.step.iteration
            else slot
        )
        slots.setdefault(key, []).append((index, node, slot))
    by_step = {}
    for call in calls:
        if call["kind"] == "method":
            continue
        host = call["detail"].get("formal_host") or {}
        if host.get("snapshot_digest") == task["pack_digest"] and host.get(
            "task_id"
        ) == str(task_id):
            by_step.setdefault(host.get("slot"), []).append(call)
    for slot, scope in plan.resources.items():
        idx, node, _ = slots[slot][0]
        matches = [
            call for _, _, physical in slots[slot] for call in by_step.get(physical, ())
        ]
        deadline = scope.deadline(start)
        ctx = context_key(task, scope)
        prior = last.get(ctx)
        original = deadline
        status, deadline = current_permission(task, plan, scope, prior, now)
        active = any(i == cursor for i, _, _ in slots[slot])
        done = all(i < cursor for i, _, _ in slots[slot])
        relevant = next(
            (
                c
                for c in reversed(matches)
                if str(c.get("attempt_id")) == str(task.get("active_attempt_id"))
            ),
            None,
        )
        # The execution permission covers the frozen path. An issued adapter grant can
        # only further restrict it. Withdraw both in the same locked transaction.
        current = None
        if relevant and (auth := relevant["detail"].get("authorization")):
            cid = auth.get("call_id")
            raw = await repo.method_authorization(owner, cid)
            if raw and str(relevant["parent_call_id"]) == cid:
                current = MethodAuthorization.model_validate(raw)
            if status == "active":
                if not current or current.revision != auth.get("revision"):
                    status = "unverified"
                elif current.revoked:
                    status = "withdrawn"
        md = next(m for m in plan.dependencies if m.reference == node.reference)
        source = plan.execution_source(md, slot)
        title = node.definition.capability_declaration.title
        if slot in plan.materials:
            pin = plan.materials[slot]
            title += f" · {pin.material_id} v{pin.version_no}"
        request_id = digest(["execution", ctx])
        actions: list[Action] = []
        ceiling = now + timedelta(hours=METHOD_SCOPE_HOURS)
        if plan.scope_hours:
            ceiling = min(ceiling, start + timedelta(hours=plan.scope_hours))
        if not done and not closed:
            if status in ("active", "unverified"):
                actions = ["withdraw"]
            elif ceiling > now and not relevant:
                actions = ["reconsider"] if status == "refused" else ["grant", "refuse"]
            elif (
                relevant and relevant["status"] == "awaiting_approval" and ceiling > now
            ):
                actions = ["grant"]
        path = ResourcePath(
            context=ctx,
            step_id=slot,
            title=title + " · " + " / ".join(node.path),
            index=idx,
            delivery=list(node.definition.procedure.outputs),
            depends_on=[],
            current=active,
            completed=done,
            status=status,
            last_decision=prior["operation_id"] if prior else None,
            expires_at=deadline,
            selected=None,
            delegation_options=[],
            actions=actions,
            calls=dict(Counter(c["status"] for c in matches)),
        )
        yield (
            ResourceRequest(
                request_id=request_id,
                revision=digest([request_id, task["control_revision"]]),
                requirements=list(node.definition.access_requirements),
                options=[],
                suggested=None,
                skills={},
                paths=[path],
                deadline=ceiling if status != "active" else deadline,
                waiting="refuse" in actions,
                fixed=True,
            ),
            {
                "execution": uuid5(task_id, ctx),
                "scope_id": scope.scope_id,
                "original_deadline": original,
                "revision": plan.preparation_revision,
                "issued_at": start,
                "asset_id": source.asset_id if source else None,
                "entry": plan.business_actions[slot].operation,
                "effect": plan.business_actions[slot].effect,
                "version": str(node.reference.version),
                "requirements": node.definition.access_requirements,
                **(
                    {"formal": current, "action": relevant["id"]}
                    if relevant and current and not current.revoked
                    else {}
                ),
            },
        )
