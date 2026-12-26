"""Verify the original native turn before sending a reply and track its receipt."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.application.ports.workbench import (
    AppServerConnection,
    WorkbenchStore,
)
from app.application.workbench import (
    native_mcp,
)
from app.application.workbench.execution_plan import (
    active_method_step,
    display_for_task,
    execution_for_task,
    is_dynamic,
)
from app.domain.workbench import native_approval
from app.domain.workbench.errors import (
    MethodPlanInvalid,
    NotFound,
    StaleStateVersion,
)
from app.domain.workbench.native_permissions import inside, permission_profile
from app.domain.workbench.native_registry import (
    MCP_ELICITATION,
)
from app.domain.workbench.native_target import thread_id_of
from app.domain.workbench.states import (
    Wheel,
)

if TYPE_CHECKING:
    from app.application.workbench.runner import SandboxLink

log = logging.getLogger(__name__)

type PermissionBinding = tuple[dict[str, Any], str, str]
# The native protocol wraps each question's selected strings in its own answers map.
type AnswersByQuestion = dict[str, dict[str, list[str]]]
type UserAnswers = dict[str, AnswersByQuestion]


def optional_id(value: Any) -> str | None:
    return None if value is None else str(value)


async def record_receipt(
    link: SandboxLink,
    channel_id: str,
    thread: str | None,
    rid: object,
    *,
    resolved: bool = False,
) -> None:
    if not thread or type(rid) not in (str, int) or channel_id != link.channel_id:
        return
    async with link.runner.stores() as repo, repo.transaction():
        if (
            resolved
            and link.generation is not None
            and not await link._still_held(repo, lock=True)
        ):
            return
        reply = await repo.native_reply_receipt(
            channel_id, rid, thread=thread, resolved=resolved
        )
        if not reply:
            return
        sid = str(reply["session_id"])
        event = await repo.append_event(
            session_id=sid,
            task_id=optional_id(reply["task_id"]),
            kind="approval",
            event_type="approval/resolved" if resolved else "approval/sent",
            payload={
                "approval_id": str(reply["id"]),
                "interaction_id": optional_id(reply["interaction_id"]),
                "threadId": thread,
                "turnId": reply["turn_id"],
                "decision": reply["decision"],
            },
        )
    await link.runner.publisher.publish(
        link.runner.publisher.session_channel(sid), event
    )


async def mcp_proposal(
    link: SandboxLink,
    repo: WorkbenchStore,
    session: dict[str, Any],
    params: dict[str, Any],
    *,
    lock: bool = False,
) -> dict[str, Any] | None:
    factory = link.runner.capabilities
    return await native_mcp.proposal(
        repo,
        session,
        params,
        lock=lock,
        delegations=factory(repo).resource_delegations if factory else None,
    )


async def reply(
    link: SandboxLink,
    client: AppServerConnection,
    rid: Any,
    params: dict[str, Any],
    result: dict[str, Any],
    *,
    session: dict[str, Any],
    where: dict[str, Any] | None = None,
    summary: dict[str, Any] | None = None,
    permission_binding: PermissionBinding | None = None,
) -> None:
    if client is not link.client:
        raise ConnectionError("Native request channel changed")
    channel = link.channel_id
    thread = thread_id_of(params)

    async def dispatch() -> None:
        # This commit is the dispatch boundary. After it even an uncertain
        # send must not be replayed. No DB lock spans a socket write.
        async with link.runner.stores() as repo, link._channel_transaction(repo):
            if (
                not thread
                or client is not link.client
                or channel != link.channel_id
                or link.active_turns.get(thread) != params.get("turnId")
            ):
                raise RuntimeError("Original native turn ended")
            if result.get("decision") == "accept":
                if summary is None or where is None:
                    raise RuntimeError("Approval basis unavailable")
                fresh = await reply_context(
                    link, repo, client, session, where, summary, lock=True
                )
                if summary["method"] == MCP_ELICITATION and (
                    await mcp_proposal(link, repo, session, params, lock=True)
                    != {"itemId": summary["itemId"], "mcp": summary["mcp"]}
                ):
                    raise RuntimeError("MCP tool permission changed before dispatch")
                if summary["method"] == native_approval.FILE and summary[
                    "changes"
                ] != await file_proposal(repo, session, summary["method"], params):
                    raise RuntimeError("Native proposal changed before dispatch")
                if summary.get("grant_id") and (
                    not fresh
                    or await declined(repo, fresh["task_id"], fresh["step_id"])
                    or await repo.matching_native_grant(
                        str(session["owner_actor_id"]), fresh
                    )
                    != summary["grant_id"]
                ):
                    raise RuntimeError("Native permission revoked before dispatch")
            if result.get("permissions"):
                talk = await repo.get_session(str(session["id"]), for_update=True)
                if (
                    not permission_binding
                    or permission_binding
                    != await current_permissions(link, repo, talk, params)
                ):
                    raise RuntimeError("Turn permission changed before dispatch")
            if not await repo.native_dispatch(channel, rid, thread, params["turnId"]):
                raise RuntimeError("Reply already dispatched or request closed")

    wire = result
    if summary and summary["method"] == MCP_ELICITATION:
        wire = (
            {"action": "accept", "content": {}}
            if result.get("decision") == "accept"
            else {"action": "decline"}
        )
    await client.respond(rid, wire, before_reply=dispatch)
    try:
        await record_receipt(link, channel, thread, rid)
    except Exception:  # noqa: BLE001
        # A failure to persist or publish the receipt is not a failed RPC.
        log.exception("Native write receipt unavailable")


async def reply_context(
    link: SandboxLink,
    repo: WorkbenchStore,
    client: AppServerConnection,
    session: dict[str, Any],
    where: dict[str, Any],
    summary: dict[str, Any],
    *,
    lock: bool,
) -> dict[str, Any] | None:
    """Re-read the original execution and the resources before committing an approval."""
    task = where["task"]
    attempt = None
    if task:
        current = await repo.get_task(str(task["id"]), for_update=lock)
        if (
            current["active_attempt_id"] != task["active_attempt_id"]
            or not current["active_attempt_id"]
            or current.get("cancel_requested_at")
            or (lock and current.get("paused_at"))
            or current["state"] not in ("RUNNING", "QUEUED", "WAITING")
            or current.get("waiting_reason") not in (None, "INPUT", "APPROVAL")
            or any(
                current.get(k) != task.get(k)
                for k in (
                    "current_step",
                    "workflow_version",
                    "execution_policy",
                    "accepted_plan_version",
                    "pack_digest",
                    "owner_actor_id",
                )
            )
        ):
            raise RuntimeError("Native task no longer active")
        task = current
        attempt = await repo.get_attempt(
            str(task["active_attempt_id"]), for_update=lock
        )
        if (
            attempt["task_id"] != task["id"]
            or attempt["status"] != "RUNNING"
            or (attempt.get("refs") or {}).get("permission_revocation")
            or (attempt.get("refs") or {}).get("runtime_turn_id") != summary["turnId"]
        ):
            raise RuntimeError("Native attempt no longer active")
    talk = await repo.get_session(str(session["id"]), for_update=lock)
    thread = summary["threadId"]
    if (
        not thread
        or not summary["turnId"]
        or client is not link.client
        or talk.get("archived_at")
        or talk["thread_id"] != thread
        or link.active_turns.get(thread) != summary["turnId"]
        or str(talk["sandbox_id"]) != link.sandbox_id
        or any(
            talk.get(k) != session.get(k)
            for k in (
                "active_task_id",
                "wheel",
                "agent_target",
                "owner_actor_id",
                "environment_id",
                "project_id",
                "project_root",
            )
        )
    ):
        raise RuntimeError("Native session no longer active")
    if not talk.get("environment_id"):
        return None
    env = await repo.get_environment(
        str(talk["environment_id"]),
        owner_actor_id=str(talk["owner_actor_id"]),
        for_update=lock,
    )
    target = native_approval.digest(
        {
            k: env.get(k)
            for k in (
                "name",
                "device_id",
                "host",
                "roots",
                "ceiling",
                "agent_version",
                "codex_version",
            )
        }
    )
    if lock and target != summary.get("environment_digest"):
        raise RuntimeError("Native environment changed")
    summary["environment_digest"] = target
    summary["environment_name"] = env["name"]
    return native_approval.task_scope(talk, task, attempt, env, summary, where["step"])


async def declined(
    repo: WorkbenchStore, task_id: str | None, step_id: str | None
) -> bool:
    return bool(
        task_id
        and step_id
        and any(
            a["source"] == "user" and a["decision"] in ("decline", "cancel")
            for a in await repo.list_approvals(task_id=task_id, step_id=step_id)
        )
    )


async def file_proposal(
    repo: WorkbenchStore, session: dict[str, Any], method: str, params: dict[str, Any]
) -> list[dict[str, Any]] | None:
    if method != native_approval.FILE or not all(
        isinstance(params.get(k), str) and params.get(k)
        for k in ("itemId", "turnId", "threadId")
    ):
        return None
    rows = await repo.native_change_events(
        str(session["id"]), params["threadId"], params["turnId"], params["itemId"]
    )
    return native_approval.proposals(rows, params, session.get("project_root"))


async def current_permissions(
    link: SandboxLink,
    repo: WorkbenchStore,
    session: dict[str, Any],
    params: dict[str, Any],
) -> PermissionBinding | None:
    thread = session.get("thread_id")
    env_id = session.get("environment_id")
    if (
        session.get("kind") != "work"
        or session.get("wheel") != "user"
        or session.get("active_task_id")
        or session.get("archived_at")
        or not thread
        or not params.get("turnId")
        or not params.get("itemId")
        or thread != params.get("threadId")
        or link.active_turns.get(thread) != params["turnId"]
        or not env_id
        or not inside(params.get("cwd"), session.get("project_root"))
        or params.get("environmentId") != link.runner.environment_key
    ):
        return None
    try:
        env = await repo.get_environment(
            str(env_id), owner_actor_id=str(session["owner_actor_id"])
        )
    except NotFound:
        return None
    profile = permission_profile(
        params.get("permissions"), session.get("project_root"), env
    )
    if profile:
        return profile, str(env.get("device_id") or ""), str(env.get("host") or "")
    return None


async def context(
    link: SandboxLink, repo: WorkbenchStore, session: dict[str, Any]
) -> dict[str, Any]:
    """这条线现在谁在开、在哪个 Task 的哪一步。"""
    wheel = str(session["wheel"])
    task = pack = step = None
    if wheel == Wheel.runtime and session.get("active_task_id"):
        task = await repo.get_task(str(session["active_task_id"]))
        pack = await display_for_task(repo, task)
        step = pack.step(int(task["current_step"])) if pack else None
        if is_dynamic(task):
            active = task.get("active_attempt_id")
            attempt = await repo.get_attempt(str(active)) if active else None
            if not attempt or (attempt.get("refs") or {}).get("kind") != "method_step":
                step = None  # Planning/data turns are not the next method.
            else:
                try:
                    view = await execution_for_task(repo, task)
                    assert view is not None
                    step = await active_method_step(repo, task, view)
                except MethodPlanInvalid:
                    step = None
    return {"wheel": wheel, "task": task, "pack": pack, "step": step}


async def matches_method_turn(
    repo: WorkbenchStore, task: dict[str, Any], params: dict[str, Any]
) -> bool:
    active = task.get("active_attempt_id")
    if not active or not params.get("turnId"):
        return False
    attempt = await repo.get_attempt(str(active))
    return (attempt.get("refs") or {}).get("runtime_turn_id") == params["turnId"]


async def require_original(
    link: SandboxLink,
    repo: WorkbenchStore,
    session: dict[str, Any],
    cmd: dict[str, Any],
) -> None:
    """Only this answered interaction may release its waiting channel."""
    payload, session_id = cmd["payload"], cmd["session_id"]
    pending = link.pending_threads.get(payload["request_id"])
    binding = link.pending_bindings.get(payload["request_id"])
    if (
        not pending
        or not binding
        or binding != payload.get("native_binding")
        or not payload.get("interaction_id")
        or not pending[1]
        or link.active_turns.get(pending[0]) != pending[1]
    ):
        raise RuntimeError("Original request is no longer waiting on this channel")
    if await link.session_for_thread(pending[0], repo) != session_id:
        raise RuntimeError("Approval belongs to another session")
    original = await repo.get_interaction(payload["interaction_id"])
    subject = original["prompt"]["subject"]
    if (
        str(original["session_id"]) != session_id
        or original["status"] != "consumed"
        or original["responded_by"] != session["owner_actor_id"]
        or not isinstance(payload.get("response"), dict)
        or original["response"] != payload["response"]
        or subject.get("request_id") != payload.get("request_id")
        or subject.get("native_binding") != binding
        or original["subject_digest"] != payload.get("subject_digest")
        or (
            original["subject_digest"]
            and native_approval.digest(original["prompt"]) != original["subject_digest"]
        )
        or (original["attempt_id"] and original["task_id"] != session["active_task_id"])
    ):
        raise RuntimeError("Original answer could not be verified")
    async with repo.transaction():
        if original["task_id"]:
            current = await repo.get_task(
                str(original["task_id"]),
                owner_actor_id=str(session["owner_actor_id"]),
                for_update=True,
            )
            if (
                current.get("paused_at")
                or current.get("cancel_requested_at")
                or current["control_revision"] != payload.get("control_revision")
                or current.get("active_attempt_id") != original["attempt_id"]
                or current["state"] not in ("RUNNING", "QUEUED", "WAITING")
            ):
                raise StaleStateVersion("The original reply is no longer dispatchable")
        if original.get("expires_at") and original["expires_at"] <= datetime.now(UTC):
            raise StaleStateVersion("The original request has expired")
        await repo.require_dispatch(cmd, begin=True)
