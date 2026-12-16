"""回答一个「待人回答」的交互：消费它，再把该排的命令排上（网页与跑分身测试共用）。

委托回到排队的，排一条 task.drive 接着驾驶；挂在 app-server 那边的请求（审批、Codex 反问，
带 request_id）还在等，排一条 approval.respond 把答复送到正握着连接的 runner。开步前的提问
是委托级的，没有 request_id，只需接着驾驶。
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.ledger import Ledger


async def answer_interaction(
    repo: WorkbenchStore,
    interaction_id: str,
    *,
    token: str,
    response: dict[str, Any],
    owner_actor_id: str,
    subject_digest: str | None = None,
    target_state_version: int | None = None,
) -> dict[str, Any]:
    async with repo.transaction():
        it = await repo.get_interaction(interaction_id, owner_actor_id=owner_actor_id)
        if (it.get("prompt") or {}).get("subject", {}).get("capability_call_id"):
            from app.domain.workbench.errors import InteractionRejected

            raise InteractionRejected("Business decisions require the original action")
        result = await Ledger(repo).respond_interaction(
            interaction_id,
            token=token,
            response=response,
            owner_actor_id=owner_actor_id,
            subject_digest=subject_digest,
            target_state_version=target_state_version,
        )
        if result.get("replayed"):
            return result
        if response.get("answer_id") and it["kind"] == "tool_approval":
            result["native_decision"] = {
                "answer_id": response["answer_id"],
                "decision": response["decision"],
            }
        if it["task_id"] is not None and result.get("state") == "QUEUED":
            session = await repo.get_session(str(it["session_id"]))
            await repo.enqueue_command(
                session_id=str(it["session_id"]),
                sandbox_id=str(session["sandbox_id"]),
                kind="task.drive",
                payload={"task_id": str(it["task_id"])},
            )
        request_id = ((it.get("prompt") or {}).get("subject") or {}).get("request_id")
        if it["kind"] in ("tool_approval", "question") and request_id:
            session = await repo.get_session(str(it["session_id"]))
            await repo.enqueue_command(
                session_id=str(it["session_id"]),
                sandbox_id=str(session["sandbox_id"]),
                kind="approval.respond",
                payload={
                    "request_id": request_id,
                    "interaction_id": interaction_id,
                    "subject_digest": it.get("subject_digest"),
                    "native_binding": it["prompt"]["subject"].get("native_binding"),
                    "decision": response.get("decision")
                    or ("answer" if it["kind"] == "question" else "decline"),
                    "response": response,
                },
            )
    return result


async def cancel_task(
    repo: WorkbenchStore, task_id: str, *, owner_actor_id: str
) -> dict[str, Any]:
    """停下一个委托：先记下取消意图；专家正在做某一步（在跑或卡在等人）就马上中断这一轮。"""
    async with repo.transaction():
        result = await Ledger(repo).request_cancel(
            task_id, owner_actor_id=owner_actor_id
        )
        if not result.get("interrupt"):
            return result
        task = await repo.get_task(task_id)
        talk = await repo.get_session(str(task["session_id"]), for_update=True)
        hold = (task["original_input"].get("client_context") or {}).get(
            "turn_open"
        ) or {}
        attempt_id = hold.get("attempt_id")
        if attempt_id:
            attempt = await repo.get_attempt(attempt_id)
            turn_id = (attempt.get("refs") or {}).get("runtime_turn_id")
            if turn_id and str(attempt["task_id"]) == task_id and talk["thread_id"]:
                await repo.enqueue_command(
                    session_id=str(task["session_id"]),
                    sandbox_id=str(talk["sandbox_id"]),
                    kind="turn.interrupt",
                    payload={
                        "by": "user",
                        "task_id": task_id,
                        "attempt_id": attempt_id,
                        "turn_id": turn_id,
                        "thread_id": talk["thread_id"],
                        "operation_id": str(uuid4()),
                        "session_revision": talk["state_version"],
                    },
                )
        return result
