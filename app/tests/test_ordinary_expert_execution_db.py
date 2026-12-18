"""A qualified two-step expert, normal buyer confirmation, real ledger and synthetic MCP."""

import asyncio
import json
import runpy
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from environment_fixture import simulate_presence
from formal_plan_support import setup_plan
from formal_recursive_support import register_completed, setup_recursive
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from test_capabilities_db import approval
from test_formal_expert_intake_db import web_app
from test_knowbot_test_runs_db import runner_for
from test_workbench_ledger_db import db as db
from test_workbench_task_runtime_db import ScriptedAppServer, close, drive

from app.application.workbench.execution_evidence import execution_evidence
from app.application.workbench.find_expert import FindExpertService
from app.domain.workbench.formal_method_generated import MethodRef
from app.domain.workbench.formal_recursive import node_key
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints import capability_routes
from app.interfaces.http.web import workbench_expert as routes

WHEEL_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic/versions/20261123_0061_task_runtime_wheel.py"
)


async def round_trip_wheel_migration(db, task, session_id):
    def migrate(connection, direction):
        with Operations.context(MigrationContext.configure(connection)):
            runpy.run_path(str(WHEEL_MIGRATION))[direction]()

    async with db.begin() as session:
        repo = WorkbenchRepository(session)
        connection = await session.connection()
        before = await repo.get_session(session_id)
        events = await repo.list_events(session_id=session_id)
        assert before["wheel"] == "runtime" and str(before["active_task_id"]) == task
        assert any(
            e["type"] == "wheel/handover" and e["payload"]["to"] == "runtime"
            for e in events
        )
        for direction, owner, invalid in (
            ("downgrade", "advisor", "runtime"),
            ("upgrade", "runtime", "advisor"),
        ):
            await connection.run_sync(migrate, direction)
            assert await repo.get_session(session_id) == {**before, "wheel": owner}
            assert await repo.list_events(session_id=session_id) == events
            with pytest.raises(IntegrityError, match="ck_workbench_sessions_wheel"):
                async with session.begin_nested():
                    await session.execute(
                        text(
                            "UPDATE workbench_sessions SET wheel=:owner WHERE id=:sid"
                        ),
                        {"owner": invalid, "sid": session_id},
                    )


@pytest.mark.parametrize(
    ("nested", "revoke"),
    [
        (False, None),
        (True, None),
        (False, "qualification"),
        (True, "qualification"),
        (True, "parent_scope"),
    ],
)
async def test_normal_execution_uses_confirmed_revision_and_per_step_approval(
    db, monkeypatch, revoke, nested
):
    ctx = await setup_recursive(db) if nested else await setup_plan(db)
    expert = await register_completed(db, ctx)
    ctx.remote.calls.clear()
    qualified = set((expert.reference, ctx.leaf.reference))
    if nested:
        qualified.update(e.reference for e in ctx.experts)
    steps = 4 if nested else 2

    async with selected_match(
        db, monkeypatch, expert, qualified, ctx.owner, ctx.factory
    ) as match:
        client, path, selected, runner, factory, model = match
        try:
            prep = (await client.get(path + "/preparation")).json()
            bindings = {
                "expected_revision": 0,
                "review_digest": selected["review_digest"],
                "model_choices": {},
                "budget_limit": "1",
                "values": {"to": "test@example.test"},
                "accounts": {
                    k: v[0]["pin"] for k, v in prep["account_options"].items()
                },
                "materials": {},
            }
            assert (
                await client.put(path + "/preparation", json=bindings)
            ).status_code == 200
            view = (await client.get(path + "/execution-preview?revision=1")).json()
            assert not view["dispatch_gap"] and not view["issues"], view
            assert not view["model_rows"] and not view["task_models"]
            if not nested and not revoke:
                async with db() as session, session.begin():
                    repo = WorkbenchRepository(session)
                    match_task = await repo.get_task(view["task_id"])
                    eid = str(match_task["environment_id"])
                    await simulate_presence(repo.session, eid, "offline")
                offline = (
                    await client.get(path + "/execution-preview?revision=1")
                ).json()
                assert offline["dispatch_gap"] == "environment_offline"
                rejected = await client.put(
                    path + "/execution",
                    json={
                        "revision": 1,
                        "preview_digest": view["preview_digest"],
                        "resources": [
                            {"scope_id": s["resource_id"]} for s in view["steps"]
                        ],
                    },
                )
                assert rejected.status_code == 409 and not ctx.remote.calls
                async with db() as session, session.begin():
                    repo = WorkbenchRepository(session)
                    assert not await repo.latest_task_payload(
                        view["task_id"], "task/formal_expert_execution_confirmed"
                    )
                    await simulate_presence(repo.session, eid, "online")
            assert view["steps"][1]["from_outputs"]["to"] == {
                "step": ["first", "first"] if nested else ["first"],
                "output": "receipt",
            }
            if nested:
                assert view["scope_hours"] == 24
                assert [e["path"] for e in view["subexperts"]] == [
                    ["first"],
                    ["second"],
                ]
                assert all(
                    e["reference"] == ctx.experts[0].reference.model_dump(mode="json")
                    for e in view["subexperts"]
                )
                assert view["steps"][2]["from_outputs"]["to"] == {
                    "step": ["first"],
                    "output": "final_receipt",
                }
            body = {
                "revision": 1,
                "resources": [{"scope_id": s["resource_id"]} for s in view["steps"]],
                "preview_digest": view["preview_digest"],
            }
            refused = await client.put(
                path + "/execution",
                json={**body, "preview_digest": "sha256:" + "0" * 64},
            )
            assert refused.status_code == 409
            responses = await asyncio.gather(
                *(client.put(path + "/execution", json=body) for _ in range(2))
            )
            assert responses[0].status_code == 200, responses[0].text
            receipt = responses[0].json()
            assert receipt == responses[1].json()
            # An older window with different selections is not an exact retry.
            assert (
                await client.put(
                    path + "/execution",
                    json={**body, "approved_actions": ["sha256:" + "0" * 64]},
                )
            ).status_code == 409
            assert (
                await client.put(
                    path + "/execution", json={**body, "accept_envelope": True}
                )
            ).status_code == 422
            task = receipt["task_id"]
            assert (await client.get(path)).json()["execution"] == receipt
            for i in range(steps):
                await drive(runner)
                async with db() as s:
                    repo = WorkbenchRepository(s)
                    attempts = await repo.list_attempts(task)
                    assert len(attempts) == i + 1, attempts
                    call = await repo.capability_call(
                        ctx.owner, attempts[-1]["refs"]["capability_call_id"]
                    )
                    assert (
                        call["status"] == "awaiting_approval"
                        and len(ctx.remote.calls) == i
                    )
                    assert await repo.test_run_for_task(task) is None
                    opened = await repo.list_task_events(
                        task, types=("attempt/opened",)
                    )
                    assert len(opened) == i + 1
                    for index, event in enumerate(opened):
                        record = await execution_evidence(
                            repo,
                            str(call["session_id"]),
                            str(event["id"]),
                            str(ctx.owner),
                        )
                        assert record.path == "program"
                        assert record.operation_status == (
                            "awaiting_approval" if index == i else "succeeded"
                        )
                        assert record.calls is None and record.reported_model is None
                        assert str(call["id"]) not in record.model_dump_json()
                    assert len(ctx.remote.calls) == i
                if i == 1 and not revoke:
                    await runner._shutdown()
                    if not nested:
                        await round_trip_wheel_migration(db, task, call["session_id"])
                    runner = runner_for(db)
                    runner.capabilities = factory
                    await drive(runner)
                    async with db() as s:
                        restored = await WorkbenchRepository(s).capability_call(
                            ctx.owner, call["id"]
                        )
                        assert restored["status"] == "awaiting_approval"
                        assert restored["interaction_id"] == call["interaction_id"]
                        assert len(ctx.remote.calls) == 1
                if revoke and i == 1:
                    if revoke == "parent_scope":
                        async with db() as s:
                            repo = WorkbenchRepository(s)
                            async with repo.transaction():
                                parent = await repo.call_by_key(
                                    ctx.owner,
                                    call["session_id"],
                                    node_key(task, ["first"]),
                                )
                                assert parent is not None
                                auth = await repo.method_authorization(
                                    ctx.owner, parent["id"], lock=True
                                )
                                assert auth is not None
                                await repo.save_method_authorization(
                                    ctx.owner,
                                    call["session_id"],
                                    {
                                        **auth,
                                        "revoked": True,
                                        "revision": auth["revision"] + 1,
                                    },
                                    previous=auth["revision"],
                                )
                        refused = await client.post(
                            f"/api/workbench/capability-calls/{call['id']}/decision",
                            json=approval(call).model_dump(mode="json"),
                        )
                        assert refused.status_code == 409, refused.text
                    else:
                        qualified.remove(
                            ctx.experts[0].reference if nested else ctx.leaf.reference
                        )
                    await drive(runner)
                    assert len(ctx.remote.calls) == 1
                    break
                answer = await client.post(
                    f"/api/workbench/capability-calls/{call['id']}/decision",
                    json=approval(call).model_dump(mode="json"),
                )
                assert answer.status_code == 200, answer.text
            await drive(runner)
            async with db() as s:
                repo = WorkbenchRepository(s)
                final = (await repo.get_task(task))["state"]
                restored_session = await repo.get_session(call["session_id"])
                assert (
                    restored_session["wheel"] == "user"
                    and restored_session["active_task_id"] is None
                )
                returns = [
                    event
                    for event in await repo.list_events(session_id=call["session_id"])
                    if event["type"] == "wheel/return" and str(event["task_id"]) == task
                ]
                assert len(returns) == 1 and returns[0]["payload"]["from"] == "runtime"
            assert final == ("FAILED" if revoke else "SUCCEEDED")
            base = f"/api/workbench/tasks/{task}"
            handback = await client.get(base + "/handoffs")
            assert handback.status_code == 200
            assert handback.json()["parents"]
            assert "no-store" in handback.headers["cache-control"]
            for field in (
                "test@example.test",
                "workspace_path",
                "outputs",
                "inputs",
                "gateway",
                "next_owner",
            ):
                assert field not in handback.text
            detail = await client.get(base)
            assert set(detail.json()) == {"task"}
            assert "test@example.test" not in detail.text
            history = await client.get(
                f"/api/workbench/sessions/{call['session_id']}/events?limit=1000"
            )
            assert (
                history.status_code == 200 and "method/delegation" not in history.text
            )
            if revoke:
                assert not any(
                    "outputs" in r
                    for p in handback.json()["parents"]
                    for c in p["children"]
                    for h in c["rounds"]
                    for r in h["receipts"]
                )
            else:
                refs = [
                    ref
                    for group in handback.json()["parents"]
                    for c in group["children"]
                    for h in c["rounds"]
                    for row in h["receipts"]
                    for ref in row["artifacts"]
                ]
                assert len(refs) >= steps and all(ref["version"] == 1 for ref in refs)

            assert len(ctx.remote.calls) == (1 if revoke else steps)
            assert (await client.put(path + "/execution", json=body)).json() == receipt
            finished = (await client.get(path)).json()
            assert finished["execution_state"] == final
            assert finished["delivery"] == (
                None
                if revoke
                else {
                    "summary_receipt"
                    if nested
                    else "final_receipt": "test@example.test"
                }
            )
            if nested and not revoke:
                async with db() as s:
                    repo = WorkbenchRepository(s)
                    stored = await repo.get_task(task)
                    assert stored["pack_snapshot"]["scope_hours"] == view["scope_hours"]
                    deadline = stored["created_at"] + timedelta(
                        hours=view["scope_hours"]
                    )
                    for name in ("first", "second"):
                        row = await repo.call_by_key(
                            ctx.owner, call["session_id"], node_key(task, [name])
                        )
                        assert row is not None
                        assert row["detail"]["exports"]["outputs"] == {
                            "final_receipt": "test@example.test"
                        }
                        assert row["status"] == "succeeded"
                        scope = await repo.method_authorization(ctx.owner, row["id"])
                        assert scope is not None
                        assert datetime.fromisoformat(scope["expires_at"]) == deadline
                        child = await repo.call_by_key(
                            ctx.owner,
                            call["session_id"],
                            node_key(task, [name, "first"]),
                        )
                        assert child is not None
                        assert child["parent_call_id"] == row["id"]
            assert len(model.turn_inputs) == 1
        finally:
            if runner is not match[3]:
                await close(runner)


@asynccontextmanager
async def selected_match(
    db,
    monkeypatch,
    expert,
    qualified,
    owner,
    make_capabilities,
    *,
    market=None,
    subject="author",
    token=None,
    library=None,
    from_work=False,
    question="Please return a receipt",
    planning_choice=None,
    incubations=None,
):
    class Market:
        async def planning_window(self, subject, offset, limit):
            assert planning_choice is not None and offset == 0
            return list(qualified)[:limit], False

        async def planning_formal_refs(self, subject, refs):
            assert subject == "author"
            return qualified.intersection(MethodRef.model_validate(r) for r in refs)

    def factory(repo):
        caps = make_capabilities(repo)
        caps.formal_sources.market = market if market is not None else Market()
        return caps

    ref = expert.reference.model_dump(mode="json")
    promise, statement = next(
        iter(expert.draft.definition.capability_declaration.promises.items())
    )
    proposal = {
        "contract": "knowbench/expert-match/v5",
        "requirements": [
            {
                "id": "r",
                "kind": "result",
                "statement": "Return a receipt",
                "question_quote": "receipt",
                "required": True,
            }
        ],
        "outcome": "candidates",
        "picks": [
            {
                "reference": ref,
                "reason": "Notice",
                "coverage": [
                    {"requirement": "r", "promise": promise, "quote": statement}
                ],
                "limitations": [],
            }
        ],
        "explanation": "One candidate",
        "clarification": None,
    }
    replies = [json.dumps(proposal)]
    if planning_choice is not None:
        replies = [json.dumps(planning_choice)]
    model = ScriptedAppServer(replies)
    await model.start()
    runner = runner_for(db)
    runner.capabilities = factory
    try:
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                await s.execute(
                    text(
                        "update workbench_sandboxes set app_server_url=:url,token_ref='inline:t' where owner_actor_id=:owner"
                    ),
                    {"url": f"ws://127.0.0.1:{model.port}", "owner": owner},
                )
                env = await s.scalar(
                    text(
                        "select id from workbench_environments where owner_actor_id=:owner limit 1"
                    ),
                    {"owner": owner},
                )
                project = await repo.create_project(
                    owner_actor_id=owner,
                    environment_id=str(env),
                    workspace_root="/home/u/research",
                    path="ordinary",
                    title="Ordinary",
                )
            origin = {}
            if from_work:
                from app.application.workbench.session_service import SessionService

                source = await SessionService(repo).start(
                    owner_actor_id=owner, project_id=project, kind="work"
                )
                async with repo.transaction():
                    prompt = await repo.append_event(
                        session_id=source["session_id"],
                        kind="turn",
                        event_type="turn/requested",
                        payload={"text": "source question", "by": "user"},
                    )
                origin = {
                    "source_session": source["session_id"],
                    "source_event": str(prompt["id"]),
                }
        from test_workbench_routes import principal

        from app.interfaces.http.middleware.auth import get_web_current_user

        app = web_app(db, None, monkeypatch)
        app.dependency_overrides[get_web_current_user] = lambda: principal(
            owner
        ).model_copy(update={"subject": subject})

        def finder(session):
            repo = WorkbenchRepository(session, browser_view=True)
            capabilities = factory(repo)
            return FindExpertService(
                repo,
                formal_registry=capabilities.formal_sources.registry,
                incubations=incubations,
                planning_owners=frozenset({subject}),
                material_read_enabled=capabilities.data_function is not None,
                script_enabled=capabilities.script_executor is not None,
                instruction_service=capabilities.instruction_service,
            )

        monkeypatch.setattr(routes, "find_expert_service", finder)

        async def service():
            async with db() as s:
                yield factory(WorkbenchRepository(s, browser_view=True))

        app.dependency_overrides[capability_routes.service] = service
        app.dependency_overrides[capability_routes.method_read_service] = service
        app.dependency_overrides[routes.get_web_knowbase_token_provider] = lambda: token
        if library:
            monkeypatch.setattr(routes, "knowbase_v2", lambda: library)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.post(
                f"/api/workbench/projects/{project}/find-expert",
                json={
                    **(
                        {"retain_empty": True}
                        if planning_choice
                        else {"reference": ref}
                    ),
                    "question": question,
                    "idempotency_key": "normal-expert-match",
                    **origin,
                    "match_budget": {"limit": "2", "currency": "CNY"},
                    "match_contract": "knowbench/expert-match/v5",
                },
            )
            assert response.status_code == 201, response.text
            match = response.json()["task_id"]
            path = "/api/workbench/find-expert/" + match
            await drive(runner)
            result = (await client.get(path)).json()
            assert "formal" in result, result
            selected = {
                "reference": ref,
                "review_digest": result["formal"]["review_digest"],
            }
            if planning_choice is None:
                assert (
                    await client.put(path + "/selection", json=selected)
                ).status_code == 200
            else:
                assert result["formal"]["source"] == "empty_directory"
            yield client, path, selected, runner, factory, model
    finally:
        await close(runner)
        await model.close()
