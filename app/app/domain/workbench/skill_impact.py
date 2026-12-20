"""Resolve actual, remaining Skill pins against the same plan as the execution driver."""

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.formal_execution import (
    expanded_plan,
    host_snapshot,
    plan_slot,
    recursive_plan,
)
from app.domain.workbench.ordinary_expert import ConsumerPlan


def _remaining(task):
    snapshot = host_snapshot(task)
    cursor = int(task["current_step"])
    if cursor < 0:
        raise ValueError("Invalid step cursor")
    if not snapshot.dependencies:
        if cursor == 0:
            yield "direct", "direct", snapshot.draft.source
        return
    leaves = expanded_plan(snapshot).leaf_nodes
    methods = {item.reference: item for item in snapshot.dependencies}
    nested = recursive_plan(snapshot)
    for node in leaves[cursor:]:
        method = methods[node.reference]
        slot = plan_slot(node.path, nested=nested)
        source = (
            snapshot.execution_source(method, slot)
            if isinstance(snapshot, ConsumerPlan)
            else snapshot.execution_source(method)
        )
        yield slot, " / ".join(node.path), source


def skill_uses(tasks, editions, calls, selected):
    """Reconcile one planned step with any actual calls by task, execution slot and edition."""
    versions = {row["id"]: row["detail"]["version"] for row in editions}
    pending = dict(selected)
    try:
        for task in tasks:
            for slot, path, source in _remaining(task):
                if not source or str(source.asset_id) not in versions:
                    continue
                asset = str(source.asset_id)
                key = (task["id"], slot, asset)
                pending[key] = dict(
                    task_id=task["id"],
                    session_id=task["session_id"],
                    call_id=None,
                    step=path,
                    status="pinned",
                    asset_id=asset,
                    version=versions[asset],
                )
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        raise CapabilityError("Cannot verify the frozen Skill steps") from exc
    actual = []
    covered = set()
    for call in calls:
        key = (call["task_id"], call["step"], str(call["asset_id"]))
        if key in pending:
            call = {**call, "step": pending[key]["step"]}
            covered.add(key)
        actual.append(call)
    return [row for key, row in pending.items() if key not in covered] + actual
