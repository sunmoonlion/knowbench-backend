"""Browser evidence is fetched by original event. No model or external operation."""

from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import OTHER, OWNER, handover, seed
from test_workbench_ledger_db import db as db
from test_workbench_routes import make_client as make_client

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
        await SessionService(repo).accept_user_turn(
            sid, OWNER, "private input", "request"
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
            await repo.put_prefs(
                OWNER, model="other", approval_policy="never", role_bindings={}
            )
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
