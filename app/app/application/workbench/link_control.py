"""Only the original owner may control a live action or fetch its final evidence."""

from app.application.workbench.link_dispatch import record, result_for, route
from app.application.workbench.link_lookup import TERMINAL, recover
from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityOutcomeUnknown,
    digest,
)
from app.domain.workbench.link_operations import Begin, LocalReceipt
from app.domain.workbench.skill_execution import public_call

TARGET = {"pause": "pause", "resume": "run", "stop": "stop"}


async def control(svc, owner, call_id, body):
    repo = svc.repo
    async with repo.transaction(independent=True):
        call = await repo.capability_call(owner, call_id, lock=True)
        progress = call.get("local_progress")
        op = call["detail"].get("operation") or {}
        if (
            not progress
            or not op.get("local")
            or progress["generation"] != body.generation
        ):
            raise CapabilityError("Refresh the original Link action")
        if body.command == "inspect":
            if call["status"] != "unknown":
                return public_call(call)
        else:
            desired = TARGET[body.command]
            if (
                progress["control"] == desired
                and progress["control_revision"] == body.control_revision + 1
            ):
                return public_call(call)
            if (
                body.control_revision != progress["control_revision"]
                or call["status"] != "dispatching"
                or progress["control"] in ("stop", desired)
                or progress["status"] in TERMINAL
                or (desired == "run" and progress["status"] != "paused")
            ):
                raise CapabilityError("Refresh the original Link action")
            await repo.control_link(call_id, body.control_revision, desired)
            await repo.append_event(
                session_id=call["session_id"],
                task_id=call.get("task_id"),
                attempt_id=call.get("attempt_id"),
                kind="tool",
                event_type="capability/link_control",
                payload={
                    "call_id": call_id,
                    "command": body.command,
                    "control_revision": body.control_revision + 1,
                },
            )
            return public_call(await repo.capability_call(owner, call_id))

        action = await repo.link_action(owner, call_id)
        request = Begin.model_validate(action["request"])
        if (
            request.task.request_digest != call["digest"]
            or request.task.session_id != call["session_id"]
            or request.device_id != op["paired"]["device_id"]
        ):
            raise CapabilityOutcomeUnknown("The original Link request changed")
        saved = action["receipt"]
        target = (request.task.relay_user, request.device_id)
        cached = saved and saved["status"] in TERMINAL
        if not cached and (
            not svc.link_service or await route(repo, owner, op["paired"]) != target
        ):
            raise CapabilityOutcomeUnknown("Check the original paired device")

    receipt = (
        LocalReceipt.model_validate(saved)
        if cached
        else await recover(svc.link_service, request)
    )
    if receipt.status not in ("stopped", "completed"):
        raise CapabilityOutcomeUnknown("The original Link outcome remains unknown")
    async with repo.transaction(independent=True):
        if not cached and await route(repo, owner, op["paired"]) != target:
            raise CapabilityOutcomeUnknown(
                "The paired device changed during inspection"
            )
        await record(repo, owner, request, receipt)

    if receipt.status == "stopped":
        status = "failed"
        result = {"isError": True, "message": "Link stopped before verification"}
    else:
        status = "succeeded"
        result = result_for(request, receipt, op)
    return await svc.finish_dispatch(
        owner,
        call,
        digest(call["detail"]),
        {**call["detail"], "result": result},
        status,
        recovered=True,
    )
