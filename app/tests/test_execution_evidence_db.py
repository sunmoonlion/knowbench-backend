"""Browser evidence is fetched by original event. No model or external operation."""

from decimal import Decimal
from uuid import uuid4

import pytest
from model_connection_fixture import set_roles
from sqlalchemy import text
from test_workbench_ledger_db import OTHER, OWNER, handover, seed
from test_workbench_ledger_db import db as db
from test_workbench_routes import make_client as make_client
from turn_model_fixture import platform_turn

from app.application.workbench.ledger import Ledger
from app.application.workbench.session_service import SessionService
from app.domain.workbench.ai_roles import NO_AI, PLANNER
from app.domain.workbench.states import AttemptState, TaskState
from app.infrastructure.workbench.repository import WorkbenchRepository


def url(sid, event):
    return f"/api/workbench/sessions/{sid}/events/{event}/execution"


async def test_evidence_uses_only_its_own_host_events_and_never_prices_from_preferences(
    db, make_client
):
    _, _, sid = await seed(db)
    _, _, other = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        await platform_turn(
            SessionService(repo), sid, OWNER, "private input", "request"
        )
        async with repo.transaction():
            await repo.acquire_leases(runner_id="worker", ttl_seconds=60)
            [cmd] = await repo.claim_commands(claimed_by="worker")
            await repo.require_dispatch(cmd, begin=True)
            dispatch = cmd["payload"]["agent_dispatch"]
            receipt = await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/accepted",
                payload={
                    "command_id": cmd["id"],
                    "request_id": "request",
                    "by": "user",
                    "thread_id": "original",
                    "turn": {"id": "one"},
                    "agent_dispatch": dispatch,
                },
            )
            await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/started",
                payload={
                    "threadId": "original",
                    "turn": {"id": "two", "model": "not-this-turn"},
                },
            )
            await set_roles(repo, OWNER, approval_policy="never", role_bindings={})
    path = url(sid, receipt["id"])
    async with make_client(OWNER) as client:
        response = await client.get(path)
        assert response.status_code == 200
        assert "no-store" in response.headers["cache-control"]
        first = response.json()
        assert first["planned"] == dispatch["planned_model"]
        assert first["reported_model"] is None and first["reported_tokens"] is None
        assert (await client.get(url(other, receipt["id"]))).status_code == 404
        assert (await client.get(url(sid, uuid4()))).status_code == 404
    async with make_client(OTHER) as foreign:
        assert (await foreign.get(path)).status_code == 404
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/accepted",
                payload={
                    "request_id": "new",
                    "thread_id": "replacement",
                    "turn": {"id": "one"},
                    "by": "user",
                },
            )
            await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/started",
                payload={
                    "threadId": "replacement",
                    "turn": {"id": "one", "model": "different"},
                },
            )
            await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="thread/tokenUsage/updated",
                payload={
                    "threadId": "replacement",
                    "turnId": "one",
                    "cost": {"call_tokens": {"total": 300}},
                },
            )
            for method, data in [
                (
                    "turn/started",
                    {
                        "turn": {
                            "id": "one",
                            "model": "observed",
                            "modelProvider": "fixture",
                        }
                    },
                ),
                (
                    "item/completed",
                    {
                        "turnId": "one",
                        "registry_action": "command",
                        "item": {"id": "a", "command": "private command"},
                    },
                ),
                (
                    "item/completed",
                    {
                        "turnId": "one",
                        "registry_action": "command",
                        "item": {"id": "a"},
                    },
                ),
                (
                    "thread/tokenUsage/updated",
                    {
                        "turnId": "one",
                        "cost": {
                            "estimated": True,
                            "model": "estimate-only",
                            "call_tokens": {"total": 17},
                            "turn": "9",
                        },
                    },
                ),
                (
                    "thread/tokenUsage/updated",
                    {"turnId": "two", "cost": {"call_tokens": {"total": 300}}},
                ),
            ]:
                await repo.append_event(
                    session_id=sid,
                    kind="turn",
                    event_type=method,
                    payload={"threadId": "original", **data},
                )
    async with make_client(OWNER) as client:
        after = (await client.get(path)).json()
        assert (
            after["model_source"] == "executor"
            and after["reported_model"] == "observed"
        )
        assert (
            after["reported_provider"] == "fixture"
            and after["planned"] == first["planned"]
        )
        assert after["calls"] == {"command": 1} and after["reported_tokens"] == 17
        assert after["ledger_amount"] is None
        for value in (
            "private",
            "estimate-only",
            "not-this-turn",
            "credential_id",
            "other",
        ):
            assert value not in str(after)
    async with db() as s:
        assert await s.scalar(text("SELECT count(*) FROM workbench_commands")) == 1
        assert await s.scalar(text("SELECT count(*) FROM workbench_budget_ledger")) == 0
        await s.execute(
            text("""INSERT INTO workbench_session_events(id,session_id,cursor,kind,event_type,payload)
          SELECT gen_random_uuid(),session_id,99,kind,event_type,payload FROM workbench_session_events WHERE id=:id"""),
            {"id": receipt["id"]},
        )
        await s.commit()
    async with make_client(OWNER) as client:
        unresolved = (await client.get(path)).json()
        assert unresolved["path"] == "unknown" and unresolved["reported_model"] is None


@pytest.mark.parametrize("role", [NO_AI, PLANNER])
async def test_only_the_original_attempt_can_report_its_consumption(
    db, make_client, role
):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        ledger = Ledger(repo)
        task = (await ledger.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await ledger.transition(task, TaskState.VALIDATING)
        await ledger.transition(task, TaskState.QUEUED)
        attempt = (
            await ledger.open_attempt(
                task,
                human_role="not_required",
                ai_role=role,
                step_id="step",
                step_version="1",
                reserve=Decimal(1),
            )
        )["attempt_id"]
        await ledger.attempt_transition(attempt, AttemptState.RUNNING)
        await ledger.attempt_transition(
            attempt, AttemptState.COMPLETED, consumed=Decimal("0.15")
        )
        [event] = await repo.list_task_events(task, types=("attempt/opened",))
    path = url(sid, event["id"])
    async with make_client(OWNER) as client:
        response = await client.get(path)
        assert response.status_code == 200
        result = response.json()
        assert result["path"] == ("program" if role == NO_AI else "agent")
        assert (
            Decimal(result["ledger_amount"]) == Decimal("0.15")
            and result["ledger_currency"] == "CNY"
        )
        assert result["reported_model"] is None
    async with make_client(OTHER) as client:
        assert (await client.get(path)).status_code == 404


def test_execution_configuration_is_a_narrow_snapshot():
    from app.application.workbench.execution_evidence import tool_snapshot, with_family

    config = {
        "mcp_servers.sunmoon_capabilities": {
            "http_headers": {"Authorization": "private"},
            "enabled_tools": ["helper1", "helper2"],
        }
    }
    tools = tool_snapshot(config)
    config["mcp_servers.sunmoon_capabilities"]["enabled_tools"].append("extra")
    assert tools == ["helper1", "helper2"]
    params = {
        "turn": {"id": "a", "model": "reported", "modelProvider": "vendor"},
        "reported_family": "self-reported",
    }
    assert "reported_family" not in with_family(params, {})
    catalog = {("vendor", "reported"): "verified"}
    observed = with_family(params, catalog)
    catalog.clear()
    assert observed["reported_family"] == "verified"
    assert "reported_family" not in with_family(
        params, {("other", "reported"): "wrong"}
    )


async def test_file_origins_need_exact_turn_thread_and_opening(db, make_client):
    _, _, sid = await seed(db, kind="expert")
    thread = "file-thread"
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await repo.set_session_thread(sid, thread)
        ledger = Ledger(repo)
        task = (await ledger.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await ledger.transition(task, TaskState.VALIDATING)
        await ledger.transition(task, TaskState.QUEUED)

        async def fresh():
            row = await ledger.open_attempt(
                task,
                step_id="draft",
                step_version="1",
                human_role="not_required",
                ai_role=PLANNER,
            )
            await ledger.attempt_transition(row["attempt_id"], AttemptState.RUNNING)
            return row["attempt_id"]

        async def changed(turn, source=thread, status="completed", **extra):
            async with repo.transaction():
                return await repo.append_event(
                    session_id=sid,
                    kind="item",
                    event_type="item/completed",
                    payload={
                        "threadId": source,
                        "turnId": turn,
                        "item": {
                            "id": "same-item",
                            "type": "fileChange",
                            "status": status,
                            "changes": [
                                {
                                    "path": "/private/never-reveal",
                                    "diff": "sensitive text",
                                }
                            ],
                        },
                    },
                    **extra,
                )

        async def origins():
            return await repo.task_file_origins(task, owner_actor_id=OWNER)

        first = await fresh()
        early = await changed("original")
        assert not await origins()
        await ledger.attempt_transition(
            first, AttemptState.COMPLETED, turn_id="original"
        )
        second = await fresh()
        async with repo.transaction():
            refs = (await repo.get_attempt(second))["refs"]
            await repo.update_attempt(
                second, refs={**refs, "runtime_turn_id": "another"}
            )
        late = await changed("another")
        await changed("another", "other-thread")
        await changed("no-owner")
        await changed("original", "unknown")
        assert not await repo.task_file_origins(task, owner_actor_id=OTHER)
        a, b = await repo.list_task_events(task, types=("attempt/opened",))
        expected = [
            dict(change_id=early["id"], opening_id=a["id"], attempt_id=first),
            dict(change_id=late["id"], opening_id=b["id"], attempt_id=second),
        ]
        assert await origins() == expected
        async with repo.transaction():
            await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/accepted",
                payload={
                    "thread_id": "replacement",
                    "turn": {"id": "original"},
                    "by": "user",
                },
            )
        assert await origins() == expected
        async with make_client(OWNER) as client:
            response = await client.get(f"/api/workbench/tasks/{task}/steps")
            assert response.status_code == 200
            assert response.json()["file_origins"] == expected
            url = f"/api/workbench/issues?task_id={task}&event_id={a['id']}&file_index=0&file_event_id="
            preview = await client.get(url + early["id"])
            assert preview.status_code == 200
            summary = preview.json()["execution"]
            assert summary["selected"]["number"] == 1
            assert summary["file"] == {
                "target": "attempt",
                "outcome": "completed",
                "versions": "unverified",
            }
            assert (
                "never-reveal" not in preview.text
                and "sensitive text" not in preview.text
            )
            assert (await client.get(url + late["id"])).status_code == 404

            assert (
                "never-reveal" not in response.text
                and "sensitive text" not in response.text
            )
        async with make_client(OTHER) as client:
            assert (
                await client.get(f"/api/workbench/tasks/{task}/steps")
            ).status_code == 404
        async with repo.transaction():
            await repo.update_attempt(
                second, refs={**refs, "runtime_turn_id": "original"}
            )
        assert not await origins()
        async with repo.transaction():
            await repo.update_attempt(
                second, refs={**refs, "runtime_turn_id": "another"}
            )
            await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/accepted",
                payload={"turn": {"id": "original"}, "by": "user"},
            )
        assert await origins() == expected[1:]
        await changed("another", status="failed")
        assert not await origins()
