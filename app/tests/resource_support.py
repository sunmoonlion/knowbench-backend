"""Exercise only the original task's revision-checked decision path."""

from uuid import uuid4

from app.application.workbench.resource_permissions import (
    decide_resource,
    resource_page,
)
from app.domain.workbench.resource_permissions import ResourceChoice, ResourceDecision


async def current_command(svc, owner, task_id, action, **choices):
    page = await resource_page(svc, owner, task_id)
    request, path = next(
        (group, p) for group in page.requests for p in group.paths if p.current
    )
    return ResourceDecision(
        request_id=request.request_id,
        revision=request.revision,
        operation_id=uuid4(),
        action=action,
        contexts=(path.context,),
        choice=ResourceChoice(**choices) if action == "grant" else None,
    )


async def decide_current(svc, owner, panel, action, **choices):
    task_id = panel["method"]["task_id"]
    command = await current_command(svc, owner, task_id, action, **choices)
    assert command.contexts == (panel["method"]["context"],)
    await decide_resource(svc, owner, task_id, command)
    return await svc.choices.selection(owner, panel["session_id"])
