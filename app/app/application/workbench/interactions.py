"""回答一个「待人回答」的交互：消费它，再把该排的命令排上（网页与跑分身测试共用）。

委托回到排队的，排一条 task.drive 接着驾驶；挂在 app-server 那边的请求（审批、Codex 反问，
带 request_id）还在等，排一条 approval.respond 把答复送到正握着连接的 runner。开步前的提问
是委托级的，没有 request_id，只需接着驾驶。
"""

from __future__ import annotations

from typing import Any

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
        task = await repo.get_task(str(it["task_id"])) if it["task_id"] else None
        if task and task.get("paused_at"):
            if it["kind"] == "question" and (it["prompt"].get("subject") or {}).get(
                "request_id"
            ):
                await repo.append_event(
                    session_id=str(it["session_id"]),
                    task_id=str(it["task_id"]),
                    kind="task",
                    event_type="task/answer_held",
                    payload={
                        "revision": task["control_revision"],
                        "interaction_id": interaction_id,
                    },
                )
            return {
                **result,
                "paused": True,
                "control_revision": task["control_revision"],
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
            await enqueue_answer(repo, it, session, response)
    return result


async def enqueue_answer(repo, it, session, response):
    interaction_id = str(it["id"])
    request_id = it["prompt"]["subject"]["request_id"]
    return await repo.enqueue_command(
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
