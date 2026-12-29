"""Actual database and HTTP: method bindings, lazy Skill reads and approval suspension."""

import asyncio
import json
from uuid import uuid4

import pytest
from call_receipt_support import scan
from connection_change_fixture import confirm
from httpx import AsyncClient
from method_access_support import ACCESS
from resource_support import decide_current
from skill_import_fixture import Example, install_example
from sqlalchemy import text
from test_capabilities_db import OWNER, URL, Remote, approval, body, service
from test_capability_routes_db import application
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import handover, seed
from tool_invocation_support import (
    ObservedCapabilityTransport,
    read_skill,
    request_call,
)

from app.application.workbench.ledger import Ledger
from app.application.workbench.mcp_refresh import refresh
from app.domain.workbench.ai_roles import NO_AI
from app.domain.workbench.capabilities import (
    CapabilityError,
    digest,
    tool_key,
)
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.mcp_refresh import RefreshRequest
from app.domain.workbench.packs import BUILTIN_PACKS, SMOKE
from app.domain.workbench.projects import ExecutionScene
from app.domain.workbench.skill_installation import WrittenInput
from app.domain.workbench.states import TaskState
from app.infrastructure.workbench.repository import WorkbenchRepository


async def setup_method(
    db, *, access=None, remote=None, operation=None, before_grant=None, guide=None
):
    _, _, sid = await seed(db, kind="expert")
    remote = remote or Remote()
    entry = operation.tool_name if operation else "send"
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = (
            service(repo, remote, operations=(operation,))
            if operation
            else service(repo, remote)
        )
        connection = await svc.library.create_connection(OWNER, body())
        key = tool_key(connection["id"], entry)
        skill = await install_example(
            svc,
            OWNER,
            guide
            or Example(
                source=WrittenInput(kind="written", content="METHOD_SKILL_BODY"),
                name="notice",
                version="1",
                description="Create a notice",
                tool_requirements=[
                    dict(url=URL, name=entry, purpose="Deliver a confirmed notice")
                ],
            ),
        )
        unrelated = await install_example(
            svc,
            OWNER,
            Example(
                source=WrittenInput(kind="written", content="NOT_FOR_THIS_STEP"),
                name="unrelated",
                version="1",
                description="Unrelated",
            ),
        )
        task_id = (await Ledger(repo).handover(handover(sid), owner_actor_id=OWNER))[
            "task_id"
        ]
        pack = SMOKE.model_dump(mode="json")
        pack["workflow"][0]["access_requirements"] = [
            access if access is not None else ACCESS
        ]
        pack["workflow"][0]["managed_capabilities"] = {
            "tools": [
                {"url": URL, "name": entry, "requirement_id": ACCESS["requirement_id"]}
            ],
            "skills": [
                {
                    "name": skill["name"],
                    "version": skill["detail"]["version"],
                    "digest": skill["detail"]["digest"],
                }
            ],
        }
        profile = (await repo.get_task(task_id))["profile_id"]
        BUILTIN_PACKS[profile] = type(SMOKE).model_validate(
            {**pack, "profile_id": profile, "version": "1"}
        )
        selected = await svc.choices.selection(OWNER, sid)
        assert (
            not selected["editable"]
            and selected["method"]["managed_bindings_supported"]
        )
        assert selected["issues"][0]["code"] == "method_bindings_required"
        assert [a["id"] for a in selected["available_skills"]] == [skill["id"]]
        with pytest.raises(CapabilityError):
            await svc.turns.prepare(OWNER, sid, scene=ExecutionScene.METHOD)
        with pytest.raises(CapabilityError):
            await decide_current(
                svc, OWNER, selected, "grant", tools=[key], skills=[unrelated["id"]]
            )
        if before_grant:
            await before_grant(svc, task_id)
        saved = await decide_current(
            svc, OWNER, selected, "grant", tools=[key], skills=[skill["id"]]
        )
        assert not saved["issues"]
        led = Ledger(repo)
        await led.transition(task_id, TaskState.VALIDATING)
        await led.transition(task_id, TaskState.QUEUED)
        attempt = await led.open_attempt(
            task_id,
            human_role="not_required",
            ai_role=NO_AI,
            step_id=pack["workflow"][0]["step_id"],
            step_version="1",
        )
        prepared = await svc.turns.prepare(OWNER, sid, scene=ExecutionScene.METHOD)
        assert "METHOD_SKILL_BODY" not in str(prepared["inputs"])
        assert "NOT_FOR_THIS_STEP" not in str(prepared)
        config = prepared["config"]["mcp_servers.sunmoon_capabilities"]
        assert set(config["enabled_tools"]) == {
            key,
            "action_result",
            "skill_read",
            "skill_files",
        }
        assert config["tool_timeout_sec"] == 960
        token = config["http_headers"]["Authorization"].split()[1]
    return (
        sid,
        task_id,
        attempt["attempt_id"],
        connection,
        skill,
        unrelated,
        key,
        token,
        remote,
    )


async def test_refresh_of_required_connection_still_blocks_method_step(db):
    sid, _, _, conn, _, _, _, _, remote = await setup_method(db)
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote)
        await refresh(
            svc, OWNER, conn["id"], RefreshRequest(operation_id=uuid4(), revision=1)
        )
        with pytest.raises(CapabilityError, match="need attention"):
            await svc.turns.prepare(OWNER, sid, scene=ExecutionScene.METHOD)
        assert not remote.calls


async def test_step_scope_lazy_read_and_cancellation(db):
    sid, tid, aid, conn, skill, other, key, token, remote = await setup_method(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        result = await read_skill(
            svc, sid, token, {"skill_id": skill["id"], "path": "SKILL.md"}
        )
        assert "METHOD_SKILL_BODY" in str(result)
        with pytest.raises(Forbidden):
            await read_skill(
                svc, sid, token, {"skill_id": other["id"], "path": "SKILL.md"}
            )
        selection = await svc.choices.selection(OWNER, sid)
        assert not selection["editable"]
        with pytest.raises(CapabilityError):
            await decide_current(
                svc,
                OWNER,
                selection,
                "grant",
            )
        async with repo.transaction():
            await s.execute(
                text(
                    "UPDATE workbench_tasks SET cancel_requested_at=now() WHERE id=:t"
                ),
                {"t": tid},
            )
        with pytest.raises(Forbidden):
            await read_skill(
                svc, sid, token, {"skill_id": skill["id"], "path": "SKILL.md"}
            )
        with pytest.raises(Forbidden):
            await request_call(svc, sid, token, key, {"to": "test@example.test"})
        assert remote.calls == []


@pytest.mark.parametrize("decision", ["accept", "decline"])
async def test_http_method_tool_waits_for_decision_and_returns_real_result(
    db, decision
):
    sid, tid, aid, conn, skill, other, key, token, remote = await setup_method(db)
    app = application(db, remote)
    async with AsyncClient(
        transport=ObservedCapabilityTransport(app, db), base_url="http://testserver"
    ) as http:
        pending = asyncio.create_task(
            http.post(
                f"/api/mcp/capabilities/{sid}",
                headers={"Authorization": "Bearer " + token},
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": key, "arguments": {"to": "test@example.test"}},
                },
            )
        )
        try:
            for _ in range(100):
                async with db() as s:
                    repo = WorkbenchRepository(s)
                    calls = await repo.capability_calls(OWNER, sid)
                if calls:
                    break
                await asyncio.sleep(0.02)
            assert calls and not pending.done() and not remote.calls
            async with db() as s:
                assert (await WorkbenchRepository(s).get_task(tid))[
                    "state"
                ] == TaskState.WAITING
            answer = await http.post(
                f"/api/workbench/capability-calls/{calls[0]['id']}/decision",
                json=approval(calls[0], decision).model_dump(),
            )
            assert answer.status_code == 200, answer.text
            response = await asyncio.wait_for(pending, 5)
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            message = json.loads(
                next(
                    line[6:]
                    for line in response.text.splitlines()
                    if line.startswith("data: ")
                )
            )
            result = message["result"]
            assert result["isError"] == (decision == "decline")
            assert len(remote.calls) == (1 if decision == "accept" else 0)
            async with db() as s:
                assert (await WorkbenchRepository(s).get_task(tid))[
                    "state"
                ] == TaskState.RUNNING
            again = await http.post(
                f"/api/workbench/capability-calls/{calls[0]['id']}/decision",
                json=approval(calls[0], decision).model_dump(),
            )
            assert again.status_code == 200 and len(remote.calls) == (
                1 if decision == "accept" else 0
            )
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)


async def test_step_approval_expiry_and_revoke_before_dispatch(db):
    sid, tid, aid, conn, skill, other, key, token, remote = await setup_method(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        requested = await request_call(
            svc, sid, token, key, {"to": "test@example.test"}
        )
        call = await repo.capability_call(OWNER, requested["call_id"])
        await confirm(svc, OWNER, conn["id"], "pause", 1)
        with pytest.raises(CapabilityError):
            await svc.actions.decide(OWNER, call["id"], approval(call))
        assert not remote.calls
        async with repo.transaction():
            await s.execute(
                text(
                    "UPDATE workbench_interactions SET expires_at=now()-interval '1 second' WHERE id=:i"
                ),
                {"i": call["interaction_id"]},
            )
        assert (await svc.actions.method_call_result(sid, token, call["id"]))[
            "status"
        ] == "expired"
        assert (await repo.get_task(tid))["state"] == TaskState.WAITING
        await scan(db)
        assert (await repo.get_task(tid))["state"] == TaskState.RUNNING


async def test_step_transition_rejects_old_scope(db):
    sid, tid, aid, conn, skill, other, key, token, remote = await setup_method(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await s.execute(
                text(
                    "UPDATE workbench_tasks SET current_step=current_step+1 WHERE id=:t"
                ),
                {"t": tid},
            )
        with pytest.raises(Forbidden):
            await service(repo, remote).gateway.runtime(sid, token)


async def test_dynamic_plan_step_inherits_requirements_after_planning_finishes(db):
    from test_execution_plan_db import open_step
    from test_method_plans_db import accept, planned_attempt, task
    from test_skill_package import archive

    from app.domain.workbench.skill_installation import ArchiveInput

    tid, sid = await task(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        skill = await install_example(
            svc,
            OWNER,
            Example(
                source=ArchiveInput(
                    kind="zip",
                    archive_base64=archive(
                        {
                            "SKILL.md": "DYNAMIC_STEP_GUIDE",
                            "scripts/extra.py": "raise RuntimeError('unapproved package script')",
                        }
                    ),
                ),
                name="inspect",
                version="1",
                description="Inspection",
                tool_requirements=[
                    dict(url=URL, name="send", purpose="仅在本人确认后寄送周报"),
                    dict(
                        url="https://calendar.example.test/mcp",
                        name="milestones",
                        purpose="只在附加里程碑时查询",
                    ),
                ],
            ),
        )
        snapshot = (await repo.get_task(tid))["pack_snapshot"]
        next(
            unit
            for unit in snapshot["method_units"]
            if unit["contract"]["step_id"] == "inspect"
        )["contract"]["managed_capabilities"] = {
            "tools": [],
            "skills": [
                {"name": "inspect", "version": "1", "digest": skill["detail"]["digest"]}
            ],
        }
        async with repo.transaction():
            await s.execute(
                text(
                    "UPDATE workbench_tasks SET pack_snapshot=cast(:p as jsonb), pack_digest=:d WHERE id=:id"
                ),
                {
                    "p": json.dumps(snapshot),
                    "d": "sha256:" + digest(snapshot),
                    "id": tid,
                },
            )
    aid, version = await planned_attempt(db, tid)
    await accept(db, tid, aid, version)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        assert await svc.turns.hold_method(OWNER, sid)
        waiting = await repo.get_task(tid)
        assert waiting["state"] == TaskState.WAITING
        # A binding pause must not open a billable execution attempt.
        assert len(await repo.list_attempts(tid)) == 1
        selected = await svc.choices.selection(OWNER, sid)
        assert not selected["editable"] and selected["method"]["step_id"] == "inspect_1"
        from app.application.workbench.resource_permissions import resource_page

        page = await resource_page(svc, OWNER, tid)
        [option] = [o for g in page.requests for o in g.options if o.key == skill["id"]]
        assert option.available and len(option.dependencies) == 2
        assert all(
            x.status == "outside_step" and not x.candidates for x in option.dependencies
        )
        await decide_current(svc, OWNER, selected, "grant", skills=[skill["id"]])
        events = await repo.list_events(session_id=sid)
        assert any(e["type"] == "method/resourceDecided" for e in events)
        assert (await repo.get_interaction(str(waiting["active_interaction_id"])))[
            "status"
        ] == "consumed"
        assert not await svc.turns.hold_method(OWNER, sid)
    opened = await open_step(db, tid)
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        svc.script_executor = object()
        prepared = await svc.turns.prepare(OWNER, sid, scene=ExecutionScene.METHOD)
        token = prepared["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
        assert (await svc.gateway.runtime(sid, token))["runtime"]["method"][
            "attempt_id"
        ] == opened["attempt_id"]
        result = await read_skill(
            svc, sid, token, {"skill_id": skill["id"], "path": "SKILL.md"}
        )
        assert "DYNAMIC_STEP_GUIDE" in str(result)
        assert len(result["connection_dependencies"]) == 2
        assert all(
            d["status"] == "outside_step" and not d["selected_tools"]
            for d in result["connection_dependencies"]
        )
        assert not (await svc.gateway.runtime(sid, token))["runtime"]["tools"]
        for name in ("skill_run", "send", "milestones"):
            with pytest.raises(Forbidden):
                await request_call(
                    svc,
                    sid,
                    token,
                    tool_key(skill["id"], name),
                    {},
                    call_id="outside-" + name,
                )
        assert (
            '"unresolved_connection_dependencies": 0' in prepared["inputs"][0]["text"]
        )


async def test_unknown_runtime_is_rejected(db):
    async with db() as s:
        with pytest.raises(Forbidden):
            await service(WorkbenchRepository(s)).gateway.runtime(
                "00000000-0000-4000-8000-000000000000", "unknown"
            )


@pytest.mark.parametrize(
    "open_business_first, answer_business_first, choice",
    [
        (True, True, "accept"),
        (False, True, "decline"),
        (True, False, "decline"),
        (False, False, "accept"),
        (True, True, "expire"),
        (False, True, "expire"),
    ],
)
async def test_business_and_native_decisions_share_attempt_but_not_permission(
    db, open_business_first, answer_business_first, choice
):
    from test_workbench_native_waits_db import prompt_for
    from tool_invocation_support import observe_capability_call

    from app.application.workbench.expert_desk import ExpertDesk
    from app.application.workbench.interactions import answer_interaction
    from app.domain.workbench.states import WaitingReason

    sid, tid, aid, _, _, _, key, token, remote = await setup_method(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        args = {"to": "test@example.test"}
        meta = await observe_capability_call(svc, sid, key, args)
        proposal = prompt_for("a")
        proposal.subject.update(
            threadId=meta["x-codex-turn-metadata"]["thread_id"],
            turnId=meta["x-codex-turn-metadata"]["turn_id"],
        )
        native_digest = digest(proposal.model_dump())

        async def native():
            return await Ledger(repo).open_interaction(
                tid,
                kind="tool_approval",
                attempt_id=aid,
                waiting_reason=WaitingReason.APPROVAL,
                subject_digest=native_digest,
                prompt=proposal,
            )

        async def business():
            result = await svc.actions.request_call(sid, token, key, args, meta=meta)
            return await repo.capability_call(OWNER, result["call_id"])

        if open_business_first:
            action, n = await business(), await native()
        else:
            n, action = await native(), await business()

        async def answer_business():
            if choice == "expire":
                async with repo.transaction():
                    await s.execute(
                        text(
                            "update workbench_interactions set expires_at=now()-interval '1 second' where id=:iid"
                        ),
                        {"iid": action["interaction_id"]},
                    )
                result = await svc.actions.method_call_result(sid, token, action["id"])
                assert result["status"] == "expired"

                await scan(db)
            else:
                result = await svc.actions.decide(
                    OWNER, action["id"], approval(action, choice)
                )
                assert result["status"] == (
                    "succeeded" if choice == "accept" else "declined"
                )

        async def answer_native():
            await answer_interaction(
                repo,
                n["interaction_id"],
                token=n["token"],
                owner_actor_id=OWNER,
                subject_digest=native_digest,
                target_state_version=version,
                response={"decision": "decline"},
            )

        version = (await repo.get_task(tid))["state_version"]
        desk = ExpertDesk(repo)
        assert (await desk.waiting_page(owner_actor_id=OWNER))["total"] == 2
        if answer_business_first:
            await answer_business()
        else:
            await answer_native()
            assert not remote.calls
        waiting = await repo.get_task(tid)
        assert waiting["state"] == "WAITING" and waiting["state_version"] == version
        assert (await desk.waiting_page(owner_actor_id=OWNER))["total"] == 1
        assert str(waiting["active_interaction_id"]) == (
            n["interaction_id"] if answer_business_first else action["interaction_id"]
        )
        if answer_business_first:
            await answer_native()
        else:
            await answer_business()
        assert (await desk.waiting_page(owner_actor_id=OWNER))["total"] == 0
        assert (await repo.get_task(tid))["state"] in ("QUEUED", "RUNNING")
        assert len(remote.calls) == int(choice == "accept")
        assert (await repo.get_interaction(n["interaction_id"]))["response"] == {
            "decision": "decline"
        }
        assert (await repo.get_interaction(action["interaction_id"]))["status"] == (
            "expired" if choice == "expire" else "consumed"
        )
        assert (
            await s.scalar(
                text(
                    "select count(*) from workbench_commands where kind='approval.respond' and payload->>'interaction_id'=:i"
                ),
                {"i": n["interaction_id"]},
            )
            == 1
        )
