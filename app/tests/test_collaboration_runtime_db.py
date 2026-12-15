"""API and runner use the same stateless upper runtime across real transactions."""

import asyncio
import logging
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_workbench_ledger_db import OTHER, OWNER, handover, seed
from test_workbench_ledger_db import db as db
from test_workbench_runner_db import FakeAppServer, _started
from test_workbench_task_runtime_db import ANSWER, PLAN, ScriptedAppServer, close, drive
from test_workbench_task_runtime_db import seed as seed_task

from app.application.workbench import collaboration_runtime as upper
from app.application.workbench.collaboration_runtime import (
    AgentDefinition,
    AgentUnavailable,
    CollaborationRuntime,
    assignment_for,
)
from app.application.workbench.default_agent import DefaultAgent
from app.application.workbench.ledger import Ledger
from app.application.workbench.session_service import SessionService
from app.domain.workbench.ai_roles import (
    EXECUTOR,
    NO_AI,
    PLANNER,
    REVIEWER,
    RoleUnavailable,
)
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.states import AttemptRole, TaskState
from app.infrastructure.workbench.repository import (
    SqlWorkbenchStores,
    WorkbenchRepository,
)
from app.interfaces.endpoints import workbench_routes as routes


def installed(version="1", *, compatible=(), implementation=DefaultAgent):
    return AgentDefinition(
        "knowbench.default", version, implementation, frozenset(compatible)
    )


async def test_api_turn_replay_and_worker_use_same_bound_agent(db, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=upper.__name__)
    calls = []

    class Probe(DefaultAgent):
        async def start_turn(self, *args):
            calls.append(self.assignment.record())
            return await super().start_turn(*args)

    fake = FakeAppServer()
    await fake.start()
    runner, _, sid, _ = await _started(db, fake)
    monkeypatch.setattr(routes, "ensure_data_session", AsyncMock())
    monkeypatch.setattr(routes, "knowbase_v2", lambda: None)
    monkeypatch.setattr(routes, "publish_commands_wakeup", AsyncMock())

    async def submit():
        async with db() as s:
            return await routes.start_turn(
                sid,
                routes.StartTurn(text="hello", request_id="original-turn"),
                SimpleNamespace(actor_id=OWNER),
                s,
                AsyncMock(),
            )

    try:
        monkeypatch.setattr(
            upper, "runtime", CollaborationRuntime(installed(implementation=Probe))
        )
        first, replay = await asyncio.gather(submit(), submit())
        assert replay == first
        # A fresh process with a newer default must recover the accepted version.
        monkeypatch.setattr(
            upper,
            "runtime",
            CollaborationRuntime(
                installed("2"), retained=(installed(implementation=Probe),)
            ),
        )
        await runner.run_once()
        assert await submit() == first
        async with db() as s:
            events = await WorkbenchRepository(s).list_record_events(
                session_id=sid, types=("turn/requested", "turn/accepted")
            )
        request, receipt = events
        assert calls == [request["payload"]["agent_dispatch"]]
        assert receipt["payload"]["agent_dispatch"] == calls[0]
        assert calls[0]["definition_version"] == "1"
        assert calls[0]["human_role"] == "session_owner"
        assert calls[0]["ai_role"] == "interactor"
        assert "agent_id" not in calls[0]
        traces = [r.getMessage() for r in caplog.records if r.name == upper.__name__]
        assert len(traces) == 2
        for trace in traces:
            assert calls[0]["participant_id"] in trace and calls[0]["work_id"] in trace
            assert "definition_id=knowbench.default definition_version=1" in trace
            assert "hello" not in trace and OWNER not in trace
        turns = [m for m in fake.requests if m["method"] == "turn/start"]
        assert len(turns) == 1 and calls[0]["participant_id"] not in str(turns)
        assert turns[0]["params"]["model"] == "kimi-k3"
        role = upper.INTERACTOR
        assert any(
            role.instruction in str(req["params"])
            for req in fake.requests
            if req["method"] == "thread/inject_items"
        )
    finally:
        await close(runner)
        await fake.close()


async def test_no_default_no_intake_or_hidden_queue(db, monkeypatch):
    _, _, sid = await seed(db, kind="expert")
    monkeypatch.setattr(upper, "runtime", CollaborationRuntime(None))
    async with db() as s:
        repo = WorkbenchRepository(s)
        with pytest.raises(AgentUnavailable):
            await SessionService(repo).accept_user_turn(
                sid, OWNER, "hello", "test-request"
            )
        with pytest.raises(AgentUnavailable):
            await Ledger(repo).handover(handover(sid), owner_actor_id=OWNER)
        assert await repo.user_turn_receipt(sid, "test-request") is None
        assert (await repo.get_session(sid))["wheel"] == "user"
        assert await repo.list_tasks(owner_actor_id=OWNER) == []


async def test_task_dispatch_after_incompatible_pause_preserves_cost_and_attempts(
    db, monkeypatch
):
    calls = []

    class Probe(DefaultAgent):
        async def drive(self, task_id, runtime):
            calls.append(self.assignment)
            return await super().drive(task_id, runtime)

    fake = ScriptedAppServer([PLAN, ANSWER])
    await fake.start()
    runner, _, _, tid = await seed_task(db, fake)
    try:
        monkeypatch.setattr(upper, "runtime", CollaborationRuntime(installed("2")))
        await drive(runner)
        await drive(runner)
        async with db() as s:
            repo = WorkbenchRepository(s)
            old, paused = await assignment_for(repo, tid)
            assert old.definition_version == "1" and paused
            assert len(await repo.list_task_events(tid, types=("agent/paused",))) == 1
            assert not fake.turn_inputs and not await repo.list_attempts(tid)
        monkeypatch.setattr(
            upper,
            "runtime",
            CollaborationRuntime(
                installed("2", compatible=("1",), implementation=Probe)
            ),
        )
        await drive(runner)
        await drive(runner)
        async with db() as s:
            repo = WorkbenchRepository(s)
            new, paused = await assignment_for(repo, tid)
            assert calls == [new] and not paused
            assert (
                new.participant_id == old.participant_id
                and new.definition_version == "2"
            )
            assert new.work_id == tid
            attempts = await repo.list_attempts(tid)
            assert len(attempts) == len(fake.turn_inputs) == 2
            assert [a["refs"]["agent_dispatch"]["ai_role"] for a in attempts] == [
                "planner",
                "executor",
            ]
            assert all(
                a["refs"]["agent_dispatch"]["participant_id"] == old.participant_id
                for a in attempts
            )
            assert all(
                a["refs"]["agent_dispatch"]["definition_version"] == "2"
                for a in attempts
            )
            task = await repo.get_task(tid)
            assert task["state"] == "SUCCEEDED"
            assert Decimal(task["budget"]["used"]) == Decimal("0.02")
            assert Decimal(task["budget"]["reserved"]) == 0
            assert new.participant_id not in str(fake.turn_inputs)
    finally:
        await close(runner)
        await fake.close()


async def test_users_tasks_and_requested_identities_are_isolated(db):
    _, _, sid = await seed(db, kind="expert")
    _, _, second = await seed(db, owner=OTHER, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        ledger = Ledger(repo)
        first = (await ledger.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        a, _ = await assignment_for(repo, first)
        with pytest.raises(NotFound):
            await ledger.handover(
                handover(second), owner_actor_id=OTHER, continuation_of=first
            )
        forged = handover(second)
        forged.original_input.update(origin_task=first, agent_dispatch=a.record())
        other = (await ledger.handover(forged, owner_actor_id=OTHER))["task_id"]
        b, _ = await assignment_for(repo, other)
        assert a.definition_id == b.definition_id
        assert a.work_id != b.work_id and a.participant_id != b.participant_id
        await ledger.request_cancel(first, owner_actor_id=OWNER)
        assert (await repo.get_task(other))["state"] == "RECEIVED"
        fresh = (
            await ledger.handover(
                handover(sid, key="resubmit-02"), owner_actor_id=OWNER
            )
        )["task_id"]
        c, _ = await assignment_for(repo, fresh)
        assert c.participant_id != a.participant_id


async def test_active_attempt_is_not_restarted_on_upgrade(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        ledger = Ledger(repo)
        tid = (await ledger.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await ledger.transition(tid, TaskState.VALIDATING)
        await ledger.transition(tid, TaskState.QUEUED)
        await ledger.open_attempt(
            tid,
            step_id="planning",
            human_role="not_required",
            ai_role=PLANNER,
            step_version="1",
            reserve=Decimal(1),
            meta={"kind": "method_plan"},
        )
        with pytest.raises(StaleStateVersion):
            await ledger.open_attempt(
                tid,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="review",
                step_version="1",
            )
    upgraded = CollaborationRuntime(installed("2", compatible=("1",)))
    operation = AsyncMock()
    await upgraded.drive_task(SqlWorkbenchStores(db), tid, operation)
    operation.assert_not_awaited()
    async with db() as s:
        repo = WorkbenchRepository(s)
        [attempt] = await repo.list_attempts(tid)
        assignment = attempt["refs"]["agent_dispatch"]
        assert assignment["ai_role"] == "planner"
        assert assignment["definition_version"] == "1"
        assert Decimal((await repo.get_task(tid))["budget"]["reserved"]) == 1


async def test_role_change_does_not_fork_participant(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        tid = (await Ledger(repo).handover(handover(sid), owner_actor_id=OWNER))[
            "task_id"
        ]
        task = await repo.get_task(tid)
        root, paused = await assignment_for(repo, tid)
        assert not paused and root.ai_role is None and root.planned_model is None
        with pytest.raises(RoleUnavailable):
            await upper.runtime.attempt_assignment(
                repo,
                task,
                AttemptRole.acceptance,
                {},
                human_role="not_required",
                ai_role=EXECUTOR,
            )
        with pytest.raises(RoleUnavailable):
            await upper.runtime.attempt_assignment(
                repo,
                task,
                AttemptRole.execute,
                {"instruction_quote": {}, "review_phase": "blind"},
                human_role="not_required",
                ai_role=PLANNER,
            )
        for invalid in (None, "", "per_step", "admin", "session_owner"):
            with pytest.raises(RoleUnavailable):
                await upper.runtime.attempt_assignment(
                    repo,
                    task,
                    AttemptRole.execute,
                    {},
                    human_role=invalid,
                    ai_role=NO_AI,
                )
        for invalid in (None, "", "per_step"):
            with pytest.raises(RoleUnavailable):
                await upper.runtime.attempt_assignment(
                    repo,
                    task,
                    AttemptRole.execute,
                    {},
                    human_role="not_required",
                    ai_role=invalid,
                )
        assert await upper.runtime.attempt_assignment(
            repo,
            task,
            AttemptRole.execute,
            {},
            human_role="not_required",
            ai_role=NO_AI,
        ) == {"human_role": "not_required", "ai_role": "not_required"}
        direct = await upper.runtime.attempt_assignment(
            repo,
            task,
            AttemptRole.execute,
            {"ai_role": "planner", "planning_turn": 0},
            human_role="not_required",
            ai_role=EXECUTOR,
        )
        assert direct["agent_dispatch"]["human_role"] == "not_required"
        assert direct["agent_dispatch"]["ai_role"] == "executor"
        assert direct["agent_dispatch"]["planned_model"] == {
            "provider": "kimi",
            "model": "kimi-k3",
        }
        one = await upper.runtime.attempt_assignment(
            repo,
            task,
            AttemptRole.execute,
            {},
            human_role="not_required",
            ai_role=PLANNER,
        )
        two = await upper.runtime.attempt_assignment(
            repo,
            task,
            AttemptRole.acceptance,
            {},
            human_role="not_required",
            ai_role=REVIEWER,
        )
        planner, reviewer = one["agent_dispatch"], two["agent_dispatch"]
        assert planner["participant_id"] == reviewer["participant_id"]
        assert planner["ai_role"] == "planner" and reviewer["ai_role"] == "reviewer"
        assert planner["role_version"] == reviewer["role_version"] == "1"


async def test_conversation_uses_the_accepted_model_and_checks_its_connection(
    db, monkeypatch
):
    from sqlalchemy import text

    fake = FakeAppServer()
    await fake.start()
    runner, sb, sid, _ = await _started(db, fake)
    monkeypatch.setattr(routes, "ensure_data_session", AsyncMock())
    monkeypatch.setattr(routes, "knowbase_v2", lambda: None)
    monkeypatch.setattr(routes, "publish_commands_wakeup", AsyncMock())

    async def submit(key):
        async with db() as s:
            await routes.start_turn(
                sid,
                routes.StartTurn(text="hello", request_id=key),
                SimpleNamespace(actor_id=OWNER),
                s,
                AsyncMock(),
            )

    try:
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                row = await repo.add_credential(
                    owner_actor_id=OWNER,
                    sandbox_id=sb,
                    provider="kimi",
                    ciphertext="opaque",
                    hint="1234",
                    model_names=["kimi-k3", "test-model"],
                )
                await s.execute(
                    text(
                        "update workbench_sandboxes set model_credential_id=:c where id=:s"
                    ),
                    {"s": sb, "c": row["id"]},
                )
                pin = {
                    "provider": "kimi",
                    "credential_id": row["id"],
                    "model": "test-model",
                }
                await repo.put_prefs(
                    OWNER,
                    model="kimi-k3",
                    approval_policy="never",
                    role_bindings={"interactor": pin},
                )
        await submit("bound-test")
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                await repo.put_prefs(
                    OWNER,
                    model="kimi-k3",
                    approval_policy="never",
                    role_bindings={"interactor": None},
                )
        await runner.run_once()
        turns = [r["params"] for r in fake.requests if r["method"] == "turn/start"]
        assert len(turns) == 1 and turns[0]["model"] == "test-model"
        assert "opaque" not in str(fake.requests)
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                await repo.put_prefs(
                    OWNER,
                    model="kimi-k3",
                    approval_policy="never",
                    role_bindings={"interactor": pin},
                )
        await submit("revoked-test")
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                assert await repo.revoke_credential(row["id"], owner_actor_id=OWNER)
        await runner.run_once()
        assert len([r for r in fake.requests if r["method"] == "turn/start"]) == 1
    finally:
        await close(runner)
        await fake.close()


@pytest.mark.parametrize("duty", [NO_AI, PLANNER])
async def test_named_identity_attempt_is_rejected_before_reserving(db, duty):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        ledger = Ledger(repo)
        tid = (await ledger.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await ledger.transition(tid, TaskState.VALIDATING)
        await ledger.transition(tid, TaskState.QUEUED)
        before = await repo.get_task(tid)
        with pytest.raises(upper.IdentityNotOpen):
            await ledger.open_attempt(
                tid,
                step_id="plan",
                step_version="1",
                human_role="not_required",
                ai_role=duty,
                reserve=Decimal("1.75"),
                meta={"agent_id": "unavailable"},
            )
        assert not await repo.list_attempts(tid)
        assert (await repo.get_task(tid))["budget"] == before["budget"]
