"""Evaluate a step against the exact predecessor version in this invocation."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.application.ports.workbench import WorkbenchStore
from app.domain.method_contract.conditions import Decision
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.formal_method_generated import (
    MethodStep,
    Orchestration,
    ToolProcedure,
)
from app.domain.workbench.formal_method_plan_generated import evaluate_artifact_guard

type Row = dict[str, Any]


def frontier(task: Row) -> Row:
    saved = (task.get("execution_policy") or {}).get("formal_frontier") or {}
    if saved.get("skipped_steps"):
        raise CapabilityError("Original branch evidence is incomplete")
    return {
        "conditions": dict(saved.get("conditions") or {}),
        "outputs_index": dict(saved.get("outputs_index") or {}),
    }


def evaluate(
    task: Row,
    steps: Sequence[MethodStep],
    step: MethodStep,
    outputs: Row,
    versions: list[Row],
) -> Row:
    guard = step.artifact_guard
    if guard is None:
        raise CapabilityError("Missing condition for step")
    source = next((s for s in steps if s.id == guard.step), None)
    evidence = [v for v in versions if v["step_id"] == guard.step]
    if not source or guard.step not in step.depends_on or step.always_required:
        raise CapabilityError("Invalid condition source")
    choice = evaluate_artifact_guard(guard, outputs, outputs=source.outputs)
    if (
        choice.state == "pending"
        and frontier(task)["conditions"].get(guard.step, {}).get("state") == "unmet"
    ):
        choice = Decision("invalid", "source_excluded")
    if guard.step in outputs and len(evidence) != 1:
        raise CapabilityError("Missing or conflicting evidence for a condition")
    return dict(
        task_id=str(task["id"]),
        definition=task["pack_digest"],
        step=step.id,
        position=steps.index(step) + 1,
        source_position=steps.index(source) + 1,
        rule=digest(guard.model_dump(mode="json")),
        source=guard.step,
        artifact=evidence[0] if evidence else None,
        state=choice.state,
        reason=choice.reason,
    )


def confirmed(
    task: Row,
    steps: Sequence[MethodStep],
    step: MethodStep,
    outputs: Row,
    versions: list[Row],
) -> bool:
    """Return whether this step was included. Unknown facts prevent recovery."""
    original = frontier(task)["conditions"].get(step.id)
    if not step.artifact_guard:
        if original is not None:
            raise CapabilityError("Unexpected condition for a required step")
        return True
    current = evaluate(task, steps, step, outputs, versions)
    if current["state"] not in ("met", "unmet") or digest(original) != digest(current):
        raise CapabilityError("Original branch or evidence changed")
    return current["state"] == "met"


def verify_path(
    task: Row, steps: Sequence[MethodStep], outputs: Row, versions: list[Row]
) -> None:
    saved = frontier(task)
    if set(saved["conditions"]) != {s.id for s in steps if s.artifact_guard}:
        raise CapabilityError("Incomplete branch evidence")
    for step in steps:
        if confirmed(task, steps, step, outputs, versions) != (step.id in outputs):
            raise CapabilityError("Condition and execution disagree")


def summary(choices: Row) -> list[Row]:
    return [
        dict(
            step=r["position"],
            source=r["source_position"],
            version=(r["artifact"] or {}).get("version"),
            state=r["state"],
            reason=r["reason"],
        )
        for r in sorted(choices.values(), key=lambda c: c["position"])
    ]


def coverage(procedure: Orchestration | ToolProcedure, cases: Sequence[Row]) -> bool:

    if not isinstance(procedure, Orchestration):
        return True
    return all(
        {
            item["conditions"][step.id]["state"]
            for item in cases
            if item["validated"]
            and item["result"]["status"] == "passed"
            and step.id in item.get("conditions", {})
        }
        == {"met", "unmet"}
        for step in procedure.steps
        if step.artifact_guard
    )


async def record(repo: WorkbenchStore, task: Row, decision: Row) -> None:
    data = frontier(task)
    previous = data["conditions"].get(decision["step"])
    if previous is not None:
        if digest(previous) == digest(decision):
            return
        if previous["state"] != "pending":
            raise CapabilityError("A sealed branch cannot change")
    data["conditions"][decision["step"]] = decision
    policy = {**(task.get("execution_policy") or {}), "formal_frontier": data}
    task_id = str(task["id"])
    task["state_version"] = await repo.cas_task(
        task_id, expected_version=task["state_version"], execution_policy=policy
    )
    task["execution_policy"] = policy
    await repo.append_event(
        session_id=str(task["session_id"]),
        task_id=task_id,
        kind="task",
        event_type="formal/condition",
        payload=summary({decision["step"]: decision})[0],
    )
