"""Handle native approval, elicitation and per-turn permission requests."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.application.ports.workbench import (
    AppServerConnection,
    WorkbenchStore,
)
from app.application.workbench import (
    native_mcp,
    native_replies,
)
from app.application.workbench.execution_plan import (
    is_dynamic,
)
from app.domain.workbench import native_approval
from app.domain.workbench.formal_execution import is_formal_model
from app.domain.workbench.models import InteractionPrompt
from app.domain.workbench.native_registry import (
    MCP_ELICITATION,
    MCP_TOOL_CALL,
    NativeAction,
)
from app.domain.workbench.native_target import thread_id_of
from app.domain.workbench.states import (
    WaitingReason,
    Wheel,
)
from app.domain.workbench.tool_policy import (
    DECISION_CANCEL,
    DECISION_DECLINE,
    classify,
    decide,
    dependents,
    requires_file_review,
)

if TYPE_CHECKING:
    from app.application.workbench.runner import SandboxLink

log = logging.getLogger(__name__)


def _note_of(response: dict[str, Any]) -> str | None:
    """用户附在答复上的话（「拒绝，并告诉它怎么改」「停下」可附）。"""
    answer = response.get("answer")
    if isinstance(answer, dict):
        text = answer.get("text") or answer.get("note")
        return str(text).strip() or None if text else None
    if isinstance(answer, str) and answer.strip():
        return answer.strip()
    return None


async def permissions(
    link: SandboxLink, rid: Any, method: str, params: dict[str, Any]
) -> None:
    client = link.client
    assert client is not None
    denied = {"permissions": {}, "scope": "turn"}
    async with link.runner.stores() as repo:
        sid = await link.session_for_thread(thread_id_of(params), repo)
        if not sid:
            await client.respond(rid, denied)
            return
        session = await repo.get_session(sid)
        binding = await native_replies.current_permissions(link, repo, session, params)
        if not binding:
            waiter = link._turn_waiter(thread_id_of(params), params.get("turnId"))
            if waiter and waiter.get("probe_guard"):
                waiter["probe_guard"].failure = "unexpected_native_approval"
            async with link._channel_transaction(repo):
                await repo.log_approval(
                    session_id=sid,
                    task_id=None,
                    request_id=f"{link.sandbox_id}:{rid}",
                    method=method,
                    summary={
                        "registry_action": "permissions",
                        "reason": "outside_current_scope",
                        "itemId": params.get("itemId"),
                        "turnId": params.get("turnId"),
                    },
                    decision="decline",
                    source="policy",
                    interaction_id=None,
                    wheel=session["wheel"],
                    step_id=None,
                )
            await client.respond(rid, denied)
            return
    profile = binding[0]
    request_id = f"{link.sandbox_id}:{rid}"
    subject = {
        "request_id": request_id,
        "method": method,
        "registry_action": "permissions",
        "category": "permissions",
        "threadId": params["threadId"],
        "turnId": params["turnId"],
        "itemId": params["itemId"],
        "cwd": params["cwd"],
        "environmentId": params["environmentId"],
        "permissions": profile,
        "approval_kind": "codex",
        "reason": params.get("reason"),
    }
    prompt = InteractionPrompt(
        title="Codex 执行许可｜本轮额外权限",
        question=params.get("reason") or "本次请求未提供理由",
        options=[
            {"id": "accept", "label": "仅允许本轮"},
            {"id": "decline", "label": "拒绝"},
        ],
        subject=subject,
    )
    where = {"task": None, "wheel": session["wheel"], "pack": None, "step": None}
    opened, (answer, source) = await link._ask_and_wait(
        request_id,
        params["threadId"],
        params.get("turnId"),
        session=session,
        where=where,
        kind="tool_approval",
        prompt=prompt,
        waiting_reason=WaitingReason.APPROVAL,
    )
    if source == "timeout":
        await link._settle_timeout(session=session, where=where, opened=opened)
    allowed = False
    async with link.runner.stores() as repo:
        async with link._channel_transaction(repo):
            current = await repo.get_session(
                sid, owner_actor_id=str(session["owner_actor_id"]), for_update=True
            )
            interaction = await repo.get_interaction(opened["interaction_id"])
            if (
                source == "user"
                and answer
                and answer.get("decision") == "accept"
                and interaction["status"] == "consumed"
                and str(interaction["responded_by"]) == str(session["owner_actor_id"])
                and (interaction.get("response") or {}).get("decision") == "accept"
                and interaction["prompt"]["subject"] == prompt.subject
                and client is link.client
                and current.get("environment_id") == session.get("environment_id")
                and current.get("project_root") == session.get("project_root")
            ):
                allowed = binding == await native_replies.current_permissions(
                    link, repo, current, params
                )
            await repo.log_approval(
                session_id=sid,
                task_id=None,
                request_id=request_id,
                method=method,
                summary=subject,
                channel_id=link.channel_id,
                rpc_id=rid,
                decision="accept" if allowed else "decline",
                source=source,
                interaction_id=opened["interaction_id"],
                wheel=session["wheel"],
                step_id=None,
            )
    if source != "connection_lost" and client is link.client:
        await native_replies.reply(
            link,
            client,
            rid,
            params,
            {"permissions": profile, "scope": "turn"} if allowed else denied,
            session=session,
            permission_binding=binding,
        )


async def _blocked_probe(
    link: SandboxLink,
    repo: WorkbenchStore,
    session: dict[str, Any] | None,
    failure: str,
) -> bool:
    if not session or not session.get("active_task_id"):
        return False
    if not is_formal_model(await repo.get_task(str(session["active_task_id"]))):
        return False
    for waiter in link.turn_waiters.values():
        if waiter["thread_id"] == session.get("thread_id") and waiter.get(
            "probe_guard"
        ):
            waiter["probe_guard"].failure = failure
    return True


async def elicitation(link: SandboxLink, rid: Any, params: dict[str, Any]) -> None:
    """Bound forms require an explicit response to each business choice."""
    client = link.client
    assert client is not None
    mode = params.get("mode")

    async with link.runner.stores() as repo:
        thread_id = thread_id_of(params)
        session = await repo.get_session_by_thread(thread_id) if thread_id else None
        if await _blocked_probe(link, repo, session, "unexpected_elicitation"):
            await client.respond(rid, {"action": "decline"})
            return
        meta = params.get("_meta")
        if isinstance(meta, dict) and "codex_approval_kind" in meta:
            if (
                not session
                or not thread_id
                or await link.session_for_thread(thread_id, repo) != str(session["id"])
                or link.active_turns.get(thread_id) != params.get("turnId")
            ):
                await client.respond(rid, {"action": "decline"})
                return
            proposal = await native_replies.mcp_proposal(link, repo, session, params)
            if not proposal:
                await client.respond(rid, {"action": "decline"})
                return
            where = await native_replies.context(link, repo, session)
            summary = native_mcp.subject(proposal, params)
            await native_replies.reply_context(
                link, repo, client, session, where, summary, lock=False
            )
        else:
            summary = None
    if summary and session:
        await _ask(
            link,
            rid,
            request_id=f"{link.sandbox_id}:{rid}",
            method=MCP_ELICITATION,
            params=params,
            summary=summary,
            session=session,
            where=where,
            category=MCP_TOOL_CALL,
            options=list(native_mcp.OPTIONS),
            after_decline=False,
        )
        return
    log.info("MCP elicitation received sandbox=%s", link.sandbox_id)
    from app.domain.workbench.elicitation import form_questions, form_reply

    schema = params.get("requestedSchema")
    questions = form_questions(schema) if mode == "form" and session else []
    if not questions:
        await client.respond(rid, {"action": "decline"})
        return
    answers = await link._user_answers(rid, {**params, "questions": questions})
    if answers is not None:
        await client.respond(rid, form_reply(schema, answers))


async def _reject(
    client: AppServerConnection, rid: Any, method: str, params: dict[str, Any]
) -> None:
    options = native_approval.choices(method, params, root=None, environment="")
    if any(o["id"] == "decline" for o in options):
        await client.respond(rid, {"decision": "decline"})
    else:
        await client.respond_error(rid, -32600, "Native action not allowed")


async def _ask(
    link: SandboxLink,
    rid: Any,
    *,
    request_id: str,
    method: str,
    params: dict[str, Any],
    summary: dict[str, Any],
    session: dict[str, Any],
    where: dict[str, Any],
    category: str,
    options: list[dict[str, Any]],
    after_decline: bool,
) -> None:
    client = link.client
    assert client is not None
    session_id = str(session["id"])
    wheel, task, pack, step = (
        where["wheel"],
        where["task"],
        where["pack"],
        where["step"],
    )
    task_id = str(task["id"]) if task else None
    step_id = step.step_id if step else None
    is_file = category.startswith("file_change")
    subject: dict[str, Any] = {
        "request_id": request_id,
        **summary,
        "wheel": wheel,
        "after_decline": after_decline,
        "step": None
        if step is None
        else {
            "step_id": step.step_id,
            "title": step.title,
            "index": int(task["current_step"]) + 1,
        },
        "dependents": dependents(list(pack.workflow), step.step_id)
        if pack and step
        else [],
    }
    prompt = InteractionPrompt(
        title=native_mcp.TITLE
        if method == MCP_ELICITATION
        else "Codex 执行许可｜修改文件"
        if is_file
        else "Codex 执行许可｜执行命令",
        question=summary.get("reason") or "本次请求未提供理由",
        options=options,
        subject=subject,
    )
    opened, (response, source) = await link._ask_and_wait(
        request_id,
        thread_id_of(params),
        params.get("turnId"),
        session=session,
        where=where,
        kind="tool_approval",
        prompt=prompt,
        waiting_reason=WaitingReason.APPROVAL,
    )
    if source == "turn_over":
        if client is link.client:
            await client.respond_error(rid, -32600, "Original native turn ended")
        return
    if response is None:
        if source != "cancelled":
            await link._settle_timeout(session=session, where=where, opened=opened)
        response = {
            "decision": DECISION_DECLINE
            if method == MCP_ELICITATION
            else DECISION_CANCEL
        }
    decision = str(response.get("decision") or DECISION_DECLINE)
    if not any(o["id"] == decision for o in options):
        if source != "connection_lost":
            await client.respond_error(rid, -32600, "Native decision unavailable")
        return
    codex = decision
    note = _note_of(response)
    async with link.runner.stores() as repo:
        async with link._channel_transaction(repo):
            if source == "user":
                interaction = await repo.get_interaction(opened["interaction_id"])
                if (
                    interaction["status"] != "consumed"
                    or interaction["response"] != response
                    or interaction["responded_by"] != session["owner_actor_id"]
                    or interaction["subject_digest"] != opened["subject_digest"]
                    or native_approval.digest(interaction["prompt"])
                    != opened["subject_digest"]
                ):
                    raise RuntimeError("Original answer could not be verified")
            if decision == "accept":
                fresh = await native_replies.reply_context(
                    link, repo, client, session, where, summary, lock=True
                )
                if response.get("task_permission_digest"):
                    if (
                        not fresh
                        or fresh != summary.get("task_permission")
                        or fresh["digest"] != response["task_permission_digest"]
                        or await native_replies.declined(repo, task_id, step_id)
                    ):
                        raise RuntimeError("Native permission scope changed")
                    await repo.reserve_native_grant(
                        opened["interaction_id"],
                        str(session["owner_actor_id"]),
                        fresh,
                    )
            if (
                decision == "accept"
                and is_file
                and (
                    not summary.get("changes")
                    or summary["changes"]
                    != await native_replies.file_proposal(repo, session, method, params)
                )
            ):
                raise RuntimeError("File change no longer matches the proposal")
            await repo.log_approval(
                session_id=session_id,
                task_id=task_id,
                request_id=request_id,
                method=method,
                summary={**summary, "note": note} if note else summary,
                channel_id=link.channel_id,
                rpc_id=rid,
                decision=codex,
                source=source,
                interaction_id=opened["interaction_id"],
                wheel=wheel,
                step_id=step_id,
            )
    thread_id = thread_id_of(params)
    if codex == "cancel" and thread_id:
        # 停下：整轮中断。任务运行时驾驶时这一步按「用户停下」收尾（task_runtime._step_once），不是出错
        link.user_stops[thread_id] = {
            "note": note,
            "source": source,
            "step_id": step_id,
        }
    if source == "connection_lost":
        return
    await native_replies.reply(
        link,
        client,
        rid,
        params,
        {"decision": codex},
        session=session,
        where=where,
        summary=summary,
    )
    turn_id = params.get("turnId")
    if (
        codex == "decline"
        and note
        and thread_id
        and isinstance(turn_id, str)
        and turn_id
    ):
        # 「拒绝，并告诉它怎么改」= decline + turn/steer（approval.md「改得不对」）
        await link._steer(client, thread_id, turn_id, note)


async def approval(
    link: SandboxLink,
    client: AppServerConnection,
    rid: Any,
    method: str,
    params: dict[str, Any],
    action: NativeAction,
    waiter: dict[str, Any] | None,
) -> None:
    thread_id = thread_id_of(params)
    turn_id = params.get("turnId")
    request_id = f"{link.sandbox_id}:{rid}"
    category, tokens = classify(method, params)
    summary = {
        "method": method,
        "registry_action": action.name,
        "threadId": thread_id,
        "turnId": turn_id,
        "category": category,
        "command": params.get("command"),
        "tokens": list(tokens),
        "cwd": params.get("cwd"),
        "reason": params.get("reason"),
        "itemId": params.get("itemId"),
        "environmentId": params.get("environmentId"),
        "grantRoot": params.get("grantRoot"),
    }
    async with link.runner.stores() as repo:
        session_id = await link.session_for_thread(thread_id_of(params), repo)
        if session_id is None:
            await _reject(client, rid, method, params)
            return
        session = await repo.get_session(session_id)

        if await _blocked_probe(link, repo, session, "unexpected_native_approval"):
            await _reject(client, rid, method, params)
            return
        where = await native_replies.context(link, repo, session)
        wheel, task, pack, step = (
            where["wheel"],
            where["task"],
            where["pack"],
            where["step"],
        )
        task_id = str(task["id"]) if task else None
        step_id = step.step_id if step else None
        after_decline = await native_replies.declined(repo, task_id, step_id)
        changes = await native_replies.file_proposal(repo, session, method, params)
        options = native_approval.choices(
            method,
            params,
            root=session.get("project_root"),
            environment=link.runner.environment_key,
            changes=changes,
        )
        summary["approval_kind"] = "codex"
        if method == native_approval.FILE:
            summary["changes"] = changes
        # 策略只对「任务运行时驾驶且找得到步骤」有；没有 Task、找不到专家包或步骤：问人
        tier = "ask"
        if wheel == Wheel.runtime and pack is not None and step is not None:
            tier = decide(
                pack.policy_for(step), category, tokens, after_decline=after_decline
            )
        source = None
        dynamic = task is not None and is_dynamic(task)
        if (
            task is not None
            and dynamic
            and (
                step is None
                or (
                    pack is not None
                    and pack.policy_for(step).tier_of(category) == "deny"
                )
                or not await native_replies.matches_method_turn(repo, task, params)
            )
        ):
            tier = "deny"
        if requires_file_review(method, params):
            tier = "deny"
            summary["block_code"] = "file_retry_requires_review"
            # Never transfer an earlier turn's rejection to its successor.
            context = (waiter or {}).get("stall_context") or {}
            if (
                waiter
                and thread_id
                and waiter["thread_id"] == thread_id
                and link.active_turns.get(thread_id) == turn_id
                and task
                and task.get("active_attempt_id")
                and context.get("attempt_id") == str(task["active_attempt_id"])
            ):
                waiter["file_retry_blocked"] = True
        if tier == "allow" and not any(o["id"] == "accept" for o in options):
            tier = "ask"
        scope = None
        owner = str(session["owner_actor_id"])
        if any(o["id"] == "accept" for o in options) and tier != "deny":
            scope = await native_replies.reply_context(
                link, repo, client, session, where, summary, lock=False
            )
            if after_decline:
                scope = None
        if scope and tier == "ask":
            async with link._channel_transaction(repo):
                fresh = await native_replies.reply_context(
                    link, repo, client, session, where, summary, lock=True
                )
                if fresh != scope:
                    raise RuntimeError("Native permission scope changed")
                grant = await repo.matching_native_grant(owner, scope)
                if grant and not await native_replies.declined(repo, task_id, step_id):
                    tier = "allow"
                    source = "task_grant"
                    summary["grant_id"] = grant
                else:
                    summary["task_permission"] = scope
        log.info(
            "approval request sandbox=%s wheel=%s step=%s category=%s tier=%s after_decline=%s",
            link.sandbox_id,
            wheel,
            step_id,
            category,
            tier,
            after_decline,
        )
        if tier in ("allow", "deny"):
            decision = "accept" if tier == "allow" else "decline"
            async with link._channel_transaction(repo):
                if decision == "accept":
                    fresh = await native_replies.reply_context(
                        link, repo, client, session, where, summary, lock=True
                    )
                    if await native_replies.declined(repo, task_id, step_id):
                        raise RuntimeError("Native permission requires new approval")
                    if source == "task_grant" and (
                        not fresh
                        or fresh != scope
                        or await repo.matching_native_grant(owner, fresh)
                        != summary["grant_id"]
                    ):
                        raise RuntimeError("Native permission revoked")
                    if (
                        method == native_approval.FILE
                        and changes
                        != await native_replies.file_proposal(
                            repo, session, method, params
                        )
                    ):
                        raise RuntimeError("File change no longer matches the proposal")
                await repo.log_approval(
                    channel_id=link.channel_id,
                    rpc_id=rid,
                    session_id=session_id,
                    task_id=task_id,
                    request_id=request_id,
                    method=method,
                    summary=summary,
                    decision=decision,
                    source=source or "policy",
                    wheel=wheel,
                    step_id=step_id,
                )
                ev = await repo.append_event(
                    session_id=session_id,
                    kind="approval",
                    event_type="approval/policy",
                    payload={
                        "decision": decision,
                        "source": source or "policy",
                        "subject": summary,
                        "step_id": step_id,
                    },
                    task_id=task_id,
                    attempt_id=native_replies.optional_id(
                        (task or {}).get("active_attempt_id")
                    ),
                )
            await link.runner.publisher.publish(
                link.runner.publisher.session_channel(session_id), ev
            )
            if not any(o["id"] == decision for o in options):
                await client.respond_error(rid, -32600, "Native decision unavailable")
                return
            await native_replies.reply(
                link,
                client,
                rid,
                params,
                {"decision": decision},
                session=session,
                where=where,
                summary=summary,
            )
            return
    await _ask(
        link,
        rid,
        request_id=request_id,
        method=method,
        params=params,
        summary=summary,
        session=session,
        where=where,
        category=category,
        options=options,
        after_decline=after_decline,
    )
