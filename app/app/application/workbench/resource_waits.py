"""Pending resources follow their remaining steps without holding unrelated execution."""

from app.application.workbench.ledger import Ledger
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.models import InteractionPrompt
from app.domain.workbench.states import TaskState, WaitingReason


def _prompt(
    task, request_id, context, step_id, index, *, revoked=False, cost_unknown=False
):
    return InteractionPrompt(
        title="本步骤的授权已收回" if revoked else "本步骤需要资源授权",
        question=(
            "本轮已停止，费用待核对。 "
            if cost_unknown
            else "本轮已停止，已有调用和费用已保留。 "
            if revoked
            else "本步骤尚未开始。 "
        )
        + "请在原委托核对用途、范围和期限。",
        subject={
            "resource_context": context,
            "step_id": step_id,
            "step_index": index,
            "resource_request_id": request_id,
            "method_permission_revoked": revoked,
            "plan": task.get("accepted_plan_version"),
            "snapshot": task.get("pack_digest"),
        },
    )


async def _point(repo, task, item, prompt, *, blocking):
    target = task["state_version"] + 1 if blocking else None
    await repo.retarget_resource_wait(
        str(task["id"]),
        str(item["id"]),
        prompt=prompt.model_dump(mode="json"),
        target=target,
        previous=item["target_state_version"],
    )
    await repo.append_event(
        session_id=str(task["session_id"]),
        task_id=str(task["id"]),
        kind="interaction",
        event_type="interaction/resourceUpdated",
        payload={
            "interaction_id": str(item["id"]),
            "subject": prompt.subject,
            "blocking": blocking,
        },
    )


async def hold_permission(
    repo,
    task_id,
    context,
    step_id,
    *,
    request_id,
    revoked=False,
    cost_unknown=False,
    refused=False,
):
    ledger = Ledger(repo)
    if refused:
        result = await ledger.transition(
            task_id,
            TaskState.WAITING,
            waiting_reason=WaitingReason.INPUT,
            reason={"resource_refused": context},
        )
        await _held(repo, task_id, context, result["state_version"])
        return
    task = await repo.get_task(task_id, for_update=True)
    prompt = _prompt(
        task,
        request_id,
        context,
        step_id,
        int(task["current_step"]),
        revoked=revoked,
        cost_unknown=cost_unknown,
    )
    item = await repo.pending_resource_wait(task_id, request_id)
    if item:
        if item["target_state_version"] is not None:
            raise StaleStateVersion("A step is already holding this resource request")
        await _point(repo, task, item, prompt, blocking=True)
        await ledger.transition(
            task_id,
            TaskState.WAITING,
            waiting_reason=WaitingReason.INPUT,
            active_interaction_id=item["id"],
            expected_version=task["state_version"],
            reason={"resource_request_id": request_id},
        )
        return
    await ledger.open_interaction(
        task_id,
        kind="resource_permission",
        waiting_reason=WaitingReason.INPUT,
        prompt=prompt,
    )


async def _held(repo, task_id, context, version):
    task = await repo.get_task(task_id)
    await repo.append_event(
        session_id=str(task["session_id"]),
        task_id=task_id,
        kind="task",
        event_type="method/resourceHeld",
        payload={"context": context, "version": version},
    )


async def _account(repo, owner, task, item, body, paths):
    """Move the same open item to its next unmet step, or close it after the last answer."""
    task_id = str(task["id"])
    iid = str(item["id"])
    before = item["prompt"]["subject"]
    if before["resource_context"] not in paths:
        raise StaleStateVersion("The original path is no longer required")
    remaining = [
        p
        for p in paths.values()
        if p.context not in body.contexts and "refuse" in p.actions
    ]
    if remaining:
        path = remaining[0]
        if before["resource_context"] != path.context:
            prompt = _prompt(
                task,
                body.request_id,
                path.context,
                path.step_id,
                path.index,
                revoked=path.status == "withdrawn",
            )
            await _point(repo, task, item, prompt, blocking=False)
        return
    response = {"resource_operation": str(body.operation_id), "action": body.action}
    if not await repo.consume_interaction(iid, response=response, responded_by=owner):
        raise StaleStateVersion("The resource wait has changed")
    await repo.append_event(
        session_id=str(task["session_id"]),
        task_id=task_id,
        kind="interaction",
        event_type="interaction/consumed",
        payload={"interaction_id": iid, "kind": item["kind"], "response": response},
    )


async def settle_wait(repo, owner, task, session, body, paths):
    if body.action == "withdraw":
        return False
    task_id = str(task["id"])
    context = next((k for k in body.contexts if paths[k].current), None)
    pointer = task.get("active_interaction_id")
    if body.action == "reconsider":
        if not context or pointer or task["state"] != TaskState.WAITING:
            return False
        held = await repo.latest_task_payload(task_id, "method/resourceHeld")
        if held != {"context": context, "version": task["state_version"]}:
            return False
    else:
        item = await repo.pending_resource_wait(task_id, body.request_id)
        if not item:
            return False
        blocking = item["target_state_version"] is not None
        if blocking and (
            task["state"] != TaskState.WAITING
            or str(item["id"]) != str(pointer)
            or item["target_state_version"] != task["state_version"]
            or not paths.get(item["prompt"]["subject"]["resource_context"])
            or not paths[item["prompt"]["subject"]["resource_context"]].current
        ):
            raise StaleStateVersion("The resource wait has changed")
        await _account(repo, owner, task, item, body, paths)
        if not blocking or not context:
            return False
        if await repo.task_waits(task_id):
            raise StaleStateVersion("Other task requests are unresolved")
        if body.action == "refuse":
            version = await repo.cas_task(
                task_id,
                expected_version=task["state_version"],
                active_interaction_id=None,
            )
            await _held(repo, task_id, context, version)
            return False
    await Ledger(repo).transition(
        task_id,
        TaskState.QUEUED,
        expected_version=task["state_version"],
        reason={"resource_operation": str(body.operation_id)},
        active_interaction_id=None,
    )
    if task["paused_at"]:
        return False
    await repo.enqueue_command(
        session_id=str(session["id"]),
        sandbox_id=str(session["sandbox_id"]),
        kind="task.drive",
        payload={"task_id": task_id},
    )
    return True
