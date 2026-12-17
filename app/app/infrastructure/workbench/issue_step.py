"""Pin the reported step from the task's own plan and opening receipt."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.runtime_issue import ReportedStep
from app.application.workbench.execution_plan import display_for_task
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.formal_execution import (
    expanded_plan,
    host_snapshot,
    invocation_definition,
    is_formal,
    plan_slot,
    recursive_plan,
)
from app.domain.workbench.formal_method_generated import ToolProcedure
from app.infrastructure.workbench.repository import WorkbenchRepository


async def step_facts(db: AsyncSession, owner: UUID, key: UUID, revision: int) -> dict:
    repo = WorkbenchRepository(db)
    task = await repo.get_task(str(key), owner_actor_id=str(owner))
    if task["state_version"] != revision:
        return {}
    index = task["current_step"]
    if index < 0:
        return {}
    try:
        if is_formal(task):
            snapshot = host_snapshot(task)
            if isinstance(invocation_definition(snapshot).procedure, ToolProcedure):
                total, slot = 1, "direct"
                if index != 0:
                    return {}
            else:
                nodes = expanded_plan(snapshot).leaf_nodes
                total = len(nodes)
                if index >= total:
                    return {}
                slot = plan_slot(nodes[index].path, nested=recursive_plan(snapshot))
        else:
            pack = await display_for_task(repo, task)
            if not pack or not pack.workflow:
                return {}
            total = len(pack.workflow)
            if index == total and task["state"] == "SUCCEEDED":
                index -= 1
            if index >= total:
                return {}
            slot = pack.workflow[index].step_id
    except (WorkbenchError, ValueError):
        # A missing or superseded plan must not block the report itself.
        return {}
    # A rework can have multiple attempts in the same slot. Without the
    # active attempt, only one unambiguous opening is usable.
    rows = (
        await db.execute(
            text("""
        SELECT attempt_id,created_at FROM workbench_session_events
        WHERE session_id=:session AND task_id=:key AND event_type='attempt/opened'
          AND payload->>'step_id'=:slot AND attempt_id IS NOT NULL
          AND (CAST(:active AS uuid) IS NULL OR attempt_id=:active)
        LIMIT 2
    """),
            dict(
                session=task["session_id"],
                key=key,
                slot=slot,
                active=task["active_attempt_id"],
            ),
        )
    ).all()
    if len(rows) != 1:
        return {}
    step = ReportedStep(
        number=index + 1,
        total=total,
        slot=slot,
        attempt_id=rows[0].attempt_id,
        opened_at=rows[0].created_at,
    )
    return {"reported_step": step.model_dump(mode="json")}


def step_number(row) -> int | None:
    step = row.facts.get("reported_step")
    return ReportedStep.model_validate(step).number if step else None
