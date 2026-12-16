"""Reconcile elapsed approvals and lost adapter replies without dispatching work."""

import logging

from app.application.workbench.ledger import Ledger
from app.domain.workbench.states import TaskState, WaitingReason

log = logging.getLogger(__name__)


async def reconcile_calls(stores):
    async with stores() as repo:
        scopes = await repo.due_call_scopes()
    for scope in scopes:
        try:
            async with stores() as repo, repo.transaction():
                owner = str(scope["owner_actor_id"])
                sid = str(scope["session_id"])
                task = (
                    await repo.get_task(
                        str(scope["task_id"]), owner_actor_id=owner, for_update=True
                    )
                    if scope.get("task_id")
                    else None
                )
                await repo.get_session(sid, owner_actor_id=owner, for_update=True)
                await repo.recover_calls(owner, sid)
                if task and str(task["session_id"]) == sid:
                    await _release_expired_wait(repo, owner, task)
        except Exception:
            log.exception(
                "Failed to reconcile calls for session %s", scope["session_id"]
            )


async def _release_expired_wait(repo, owner, task):
    pointer = task.get("active_interaction_id")
    attempt = task.get("active_attempt_id")
    if (
        task["state"] != TaskState.WAITING
        or not pointer
        or not attempt
        or task.get("cancel_requested_at")
    ):
        return
    tid = str(task["id"])
    item = await repo.get_interaction(
        str(pointer), owner_actor_id=owner, for_update=True
    )
    cid = (item["prompt"].get("subject") or {}).get("capability_call_id")
    if (
        not cid
        or item["kind"] != "tool_approval"
        or item["status"] != "expired"
        or item["task_id"] != task["id"]
        or item["session_id"] != task["session_id"]
        or item["attempt_id"] != attempt
        or item["target_state_version"] != task["state_version"]
    ):
        return
    call = await repo.capability_call(owner, cid)
    binding = call["detail"].get("method") or {}
    if (
        call["status"] != "expired"
        or call["interaction_id"] != str(pointer)
        or call["session_id"] != str(task["session_id"])
        or call["task_id"] != tid
        or call["attempt_id"] != str(attempt)
        or binding.get("task_id") != tid
        or binding.get("attempt_id") != str(attempt)
        or call["digest"] != item["subject_digest"]
    ):
        return
    remaining = await repo.task_waits(tid)
    if remaining:
        next_item = remaining[0]
        await repo.point_to_wait(
            tid,
            version=task["state_version"],
            interaction_id=str(next_item["id"]),
            waiting_reason=WaitingReason.APPROVAL
            if next_item["kind"] == "tool_approval"
            else WaitingReason.INPUT,
        )
        return
    # Release only the blocked live attempt. Never enqueue a turn or clear a pause.
    ledger = Ledger(repo)
    await ledger.transition(
        tid,
        TaskState.QUEUED,
        expected_version=task["state_version"],
        active_interaction_id=None,
        reason={"capability_approval_expired": cid},
    )
    await ledger.transition(
        tid, TaskState.RUNNING, reason={"resume_active_attempt": str(attempt)}
    )
