"""The empty Codex MCP confirmation form must not authorize a business action."""

import asyncio
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_capabilities_db import OWNER, approval, service
from test_method_capabilities_db import setup_method
from test_workbench_ledger_db import db as db
from test_workbench_runner_db import _answer, _pending, wait_for
from tool_invocation_support import observe_capability_call

from app.application.workbench.expert_desk import ExpertDesk
from app.application.workbench.ledger import Ledger
from app.application.workbench.resource_history import detail
from app.application.workbench.runner import SandboxLink
from app.bootstrap.workbench import build_runner
from app.domain.workbench.states import AttemptState
from app.infrastructure.workbench.publisher import RedisPublisher
from app.infrastructure.workbench.repository import WorkbenchRepository

METHOD = "mcpServer/elicitation/request"


@pytest.mark.parametrize(
    "case", ["accept", "decline", "wrong_args", "ambiguous", "closed", "stale"]
)
async def test_native_tool_requires_its_own_bound_answer(db, case):
    sid, task, attempt, _, _, _, key, token, remote = await setup_method(db)
    runner = build_runner(
        db,
        publisher=RedisPublisher(None, "t"),
        runner_id="native-" + str(uuid4()),
        poll_seconds=0.05,
    )
    args = {"to": "test@example.test"}
    async with db() as session:
        repo = WorkbenchRepository(session)
        await Ledger(repo).attempt_transition(attempt, AttemptState.RUNNING)
        svc = service(repo, remote)
        meta = await observe_capability_call(svc, sid, key, args, call_id="c1")
        # The host and the provider ask distinct questions about the same item.
        talk = await repo.get_session(sid)
        sb = str(talk["sandbox_id"])
        link = SandboxLink(runner, await repo.get_sandbox(sb))
        thread = talk["thread_id"]
        turn = meta["x-codex-turn-metadata"]["turn_id"]
        link.active_turns[thread] = turn
        responses = []

        async def respond(rid, result, *, before_reply=None):
            if before_reply:
                await before_reply()
            responses.append((rid, result))

        link.client = Mock(respond=AsyncMock(side_effect=respond))
        params = {
            "threadId": thread,
            "turnId": turn,
            "serverName": "sunmoon_capabilities",
            "mode": "form",
            "requestedSchema": {"type": "object", "properties": {}},
            "message": "UNTRUSTED",
            "_meta": {
                "codex_approval_kind": "mcp_tool_call",
                "persist": ["session", "always"],
                "tool_name": key,
                "tool_params": args
                if case != "wrong_args"
                else {"to": "unapproved@example.test"},
                "tool_description": "UNTRUSTED",
            },
        }
        if case == "ambiguous":
            await observe_capability_call(svc, sid, key, args, call_id="c2")
        if case == "closed":
            async with repo.transaction():
                await repo.append_event(
                    session_id=sid,
                    kind="item",
                    event_type="item/completed",
                    payload={
                        "threadId": thread,
                        "turnId": turn,
                        "item": {"type": "mcpToolCall", "id": "c1"},
                    },
                )
        job = asyncio.create_task(link.on_server_request(17, METHOD, params))
        try:

            async def opened_or_finished():
                return job.done() or bool(await _pending(db, sid, "tool_approval"))

            assert await wait_for(opened_or_finished)
            items = await _pending(db, sid, "tool_approval")
            if case in ("wrong_args", "ambiguous", "closed"):
                await job
                assert not items and responses == [(17, {"action": "decline"})]
                return
            if job.done():
                await job
            [it] = items
            view = await ExpertDesk(repo).review(str(it["id"]), owner_actor_id=OWNER)
            subject = view["subject"]
            assert (
                subject["approval_kind"] == "codex"
                and subject["registry_action"] == "mcp_tool_call"
            )
            assert subject["itemId"] == "c1" and subject["mcp"]["operation"] == "send"
            assert "UNTRUSTED" not in str(subject) and args["to"] not in str(subject)
            assert (
                "task_permission" not in subject and "connector_call_id" not in subject
            )
            assert [row["id"] for row in view["pending"]["options"]] == [
                "accept",
                "decline",
            ]
            if case == "accept":
                from app.domain.workbench.errors import InteractionRejected

                for unsupported in (
                    {"decision": "cancel"},
                    {"decision": "accept", "task_permission_digest": "a" * 64},
                ):
                    with pytest.raises(InteractionRejected):
                        await _answer(db, sb, sid, it, unsupported)
                assert not responses and not remote.calls
            answer = {"decision": "decline" if case == "decline" else "accept"}
            drives = text(
                "SELECT count(*) FROM workbench_commands WHERE kind='task.drive' AND session_id=:sid"
            )
            before = await session.scalar(drives, {"sid": sid})
            await _answer(db, sb, sid, it, answer)
            assert await session.scalar(drives, {"sid": sid}) == before
            resumed = await repo.get_task(task)
            assert resumed["state"] == "RUNNING" and str(
                resumed["active_attempt_id"]
            ) == str(attempt)
            if case == "stale":
                async with repo.transaction():
                    await repo.capability_runtime(OWNER, sid, {})
            assert link.resolve_approval(subject["request_id"], answer)
            if case == "stale":
                with pytest.raises(RuntimeError, match="MCP"):
                    await job
                assert responses == []
                return
            await job
            assert responses == [
                (
                    17,
                    {"action": "accept", "content": {}}
                    if case == "accept"
                    else {"action": "decline"},
                )
            ]
            assert not await repo.capability_calls(OWNER, sid)
            if case == "accept":
                request = await svc.actions.request_call(
                    sid, token, key, args, meta=meta
                )
                assert request["status"] == "awaiting_approval" and not remote.calls
                call = await repo.capability_call(OWNER, request["call_id"])
                assert call["interaction_id"] != str(it["id"])
                await svc.actions.decide(OWNER, call["id"], approval(call))
                assert len(remote.calls) == 1
                pending = await detail(repo, OWNER, call["id"])
                assert pending.native == "unknown" and not pending.native_permission_id
                await link.on_notification(
                    "serverRequest/resolved", {"threadId": thread, "requestId": 17}
                )
                linked = await detail(repo, OWNER, call["id"])
                assert linked.native == "allowed_once"
                assert str(linked.native_permission_id) == str(it["id"])
                assert len(remote.calls) == 1
                async with repo.transaction():
                    await session.execute(
                        text(
                            """UPDATE workbench_calls SET detail=jsonb_set(detail,'{arguments}','{}'::jsonb) WHERE id=:id"""
                        ),
                        {"id": call["id"]},
                    )
                changed = await detail(repo, OWNER, call["id"])
                assert changed.native == "unknown" and not changed.native_permission_id
        finally:
            if not job.done():
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            if case != "accept":
                assert not remote.calls
