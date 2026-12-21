"""Reserve one metered script slot. Only the original prepare reply can defer it."""

from datetime import UTC, datetime
from decimal import Decimal

from app.application.workbench import script_stops
from app.application.workbench.script_budget import settle
from app.domain.workbench.capabilities import ScriptNotProvisioned, digest

OCCUPIED = "slot_occupied_before_creation"


def waiting(call):
    return (
        call["status"] == "pending_dispatch"
        and call.get("receipt_problem") == OCCUPIED
        and call["detail"].get("execution_kind") in ("registry_script", "formal_script")
    )


def deferred(call):
    retry_at = call.get("receipt_retry_at")
    return waiting(call) and retry_at is not None and retry_at > datetime.now(UTC)


async def prepare(svc, owner, call, payload):
    try:
        await svc.script_executor.prepare(owner, call["id"], payload)
    except ScriptNotProvisioned as exc:
        await unstarted(svc, owner, call, exc.stage)
        return False
    return True


async def unstarted(svc, owner, call, stage="before_provisioning"):
    """Keep a verified wait on the same attempt. A concurrent stop takes precedence."""
    from app.application.workbench.approved_dispatch import record_dispatch

    repo, cid = svc.repo, call["id"]
    async with repo.transaction(independent=True):
        await svc._locked_call_session(owner, call)
        current = await repo.capability_call(owner, cid, lock=True)
        if (
            stage == OCCUPIED
            and current["status"] == "dispatching"
            and current["digest"] == call["digest"]
            and current["detail"] == call["detail"]
            and current["detail"].get("result") is None
        ):
            task = await repo.get_task(str(current["task_id"]), owner_actor_id=owner)
            if not task.get("cancel_requested_at") and str(
                task["active_attempt_id"]
            ) == str(current["attempt_id"]):
                # Pending approvals already have a five-second recovery interval.
                # Recovery revalidates the original authorization and reservation.
                await record_dispatch(repo, owner, current, "pending_dispatch")
                queued = await repo.capability_call(owner, cid)
                await repo.record_call_poll(queued, OCCUPIED, 5)
                return
        await settle(
            repo,
            owner,
            cid,
            amount=Decimal("0"),
            evidence={"run_id": cid, "stage": stage},
        )
        if current["status"] != "dispatching":
            return
        detail = current["detail"]
        result = {
            **script_stops.stop_marker(detail),
            "isError": True,
            "message": "Script did not start",
        }
        await svc.finish_dispatch(
            owner, current, digest(detail), {**detail, "result": result}, "failed"
        )
