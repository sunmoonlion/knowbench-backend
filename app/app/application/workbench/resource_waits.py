"""Wait for a resource decision only. This cannot answer an approval or restart a turn."""

from app.application.workbench.ledger import Ledger
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.models import InteractionPrompt
from app.domain.workbench.states import TaskState, WaitingReason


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
    await ledger.open_interaction(
        task_id,
        kind="resource_permission",
        waiting_reason=WaitingReason.INPUT,
        prompt=InteractionPrompt(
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
                "resource_request_id": request_id,
                "method_permission_revoked": revoked,
            },
        ),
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


async def settle_wait(repo, owner, task, session, body, paths):
    if task["state"] != TaskState.WAITING or body.action == "withdraw":
        return False
    task_id = str(task["id"])
    context = next(k for k in body.contexts if paths[k].current)
    pointer = task.get("active_interaction_id")
    if pointer:
        if body.action == "reconsider":
            return False
        iid = str(pointer)
        item = await repo.get_interaction(iid, owner_actor_id=owner, for_update=True)
        if item["kind"] != "resource_permission":
            return False
        subject = item["prompt"]["subject"]
        response = {"resource_operation": str(body.operation_id), "action": body.action}
        if (
            str(item["task_id"]) != task_id
            or subject["resource_context"] != context
            or subject["resource_request_id"] != body.request_id
            or item["target_state_version"] != task["state_version"]
            or not await repo.consume_interaction(
                iid, response=response, responded_by=owner
            )
        ):
            raise StaleStateVersion("The resource wait has changed")
        await repo.append_event(
            session_id=str(session["id"]),
            task_id=task_id,
            kind="interaction",
            event_type="interaction/consumed",
            payload={"interaction_id": iid, "kind": item["kind"], "response": response},
        )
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
    else:
        held = await repo.latest_task_payload(task_id, "method/resourceHeld")
        if body.action != "reconsider" or held != {
            "context": context,
            "version": task["state_version"],
        }:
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
