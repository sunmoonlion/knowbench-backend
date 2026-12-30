"""API and runner use the same stateless upper runtime across real transactions."""

import asyncio
import logging
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from model_connection_fixture import disable_model, register_model, set_roles
from sqlalchemy import text
from test_workbench_ledger_db import OTHER, OWNER, handover, seed
from test_workbench_ledger_db import db as db
from test_workbench_runner_db import FakeAppServer, _started
from test_workbench_task_runtime_db import ANSWER, PLAN, ScriptedAppServer, close, drive
from test_workbench_task_runtime_db import seed as seed_task
from turn_model_fixture import default_choice, platform_turn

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
from app.application.workbench.turn_models import ChangedChoice, Selection, TurnChoice
from app.domain.workbench.ai_roles import (
    EXECUTOR,
    NO_AI,
    PLANNER,
    REVIEWER,
    RoleUnavailable,
)
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.states import AttemptRole, TaskState
from app.domain.workbench.turn_budget import TurnBudget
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
                routes.StartTurn(
                    resources=routes.MessageResources(mode="session"),
                    text="hello",
                    request_id="original-turn",
                    model_choice=await default_choice(
                        SessionService(WorkbenchRepository(s)), OWNER, sid
                    ),
                ),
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
            await platform_turn(
                SessionService(repo), sid, OWNER, "hello", "test-request"
            )
        with pytest.raises(AgentUnavailable):
            await Ledger(repo).handover(handover(sid), owner_actor_id=OWNER)
        assert await repo.accepted_request(OWNER, "test-request") is None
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
        await ledger.request_cancel(first, control="runtime", owner_actor_id=OWNER)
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
                routes.StartTurn(
                    resources=routes.MessageResources(mode="session"),
                    text="hello",
                    request_id=key,
                    model_choice=routes.TurnChoice(
                        platform_budget=TurnBudget(
                            scene="work", currency="CNY", limit="0.10"
                        ),
                        basis=(
                            await routes.SessionService(
                                WorkbenchRepository(s)
                            ).preview_turn_models(OWNER, session_id=sid)
                        )["basis"],
                        selected=None,
                    ),
                ),
                SimpleNamespace(actor_id=OWNER),
                s,
                AsyncMock(),
            )

    try:
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                row = await register_model(
                    repo,
                    owner_actor_id=OWNER,
                    sandbox_id=sb,
                    provider="kimi",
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
                await set_roles(
                    repo,
                    OWNER,
                    approval_policy="never",
                    role_bindings={"interactor": pin},
                )
        await submit("bound-test")
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                await set_roles(
                    repo,
                    OWNER,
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
                await set_roles(
                    repo,
                    OWNER,
                    approval_policy="never",
                    role_bindings={"interactor": pin},
                )
        await submit("revoked-test")
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                assert await disable_model(repo, OWNER, row["id"])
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


@pytest.mark.parametrize("preserve", [True, False])
async def test_unavailable_turn_version_stays_unsent_until_compatible(
    db, monkeypatch, preserve
):
    fake = FakeAppServer()
    await fake.start()
    runner, _, sid, _ = await _started(db, fake)
    try:
        async with db() as s:
            service = SessionService(WorkbenchRepository(s))
            _, original = await platform_turn(
                service, sid, OWNER, "hello", "version-hold"
            )
        before = len(fake.requests)
        monkeypatch.setattr(upper, "runtime", CollaborationRuntime(installed("2")))
        handled = await runner.run_once()
        async with db() as s:
            repo = WorkbenchRepository(s)
            service = SessionService(repo)
            state = (
                await s.execute(
                    text(
                        "SELECT status,dispatch_state,claimed_by IS NULL,dispatched_at IS NULL FROM workbench_commands WHERE id=:id"
                    ),
                    {"id": original["command_id"]},
                )
            ).one()
            assert tuple(state) == ("pending", "ready", True, True)
            assert handled == 0 and len(fake.requests) == before
            _, replay = await platform_turn(
                service, sid, OWNER, "hello", "version-hold"
            )
            assert replay["command_id"] == original["command_id"] and replay["_replay"]
            assert (await service.lookup_turn(OWNER, "version-hold"))[
                "status"
            ] == "version_hold"
        installed_now = (
            CollaborationRuntime(installed("2"), retained=(installed(),))
            if preserve
            else CollaborationRuntime(installed("2", compatible=("1",)))
        )
        monkeypatch.setattr(upper, "runtime", installed_now)
        assert await runner.run_once() == 1
        assert await runner.run_once() == 0
        async with db() as s:
            repo = WorkbenchRepository(s)
            request, receipt = await repo.list_record_events(
                session_id=sid, types=("turn/requested", "turn/accepted")
            )
            assert (
                request["payload"]["command_id"]
                == receipt["payload"]["command_id"]
                == str(original["command_id"])
            )
            assignment = request["payload"]["agent_dispatch"]
            assert receipt["payload"]["agent_dispatch"] == {
                **assignment,
                "definition_version": "1" if preserve else "2",
            }
            assert (await repo.accepted_request(OWNER, "version-hold"))[
                "ack_count"
            ] == 1
            assert await s.scalar(text("SELECT count(*) FROM workbench_calls")) == 0
        assert len([r for r in fake.requests if r["method"] == "turn/start"]) == 1
    finally:
        await close(runner)
        await fake.close()


async def test_compatible_release_cannot_restore_withdrawn_role_or_cancelled_work(
    db, monkeypatch
):
    from app.domain.workbench import ai_roles

    _, _, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        service = SessionService(repo)
        _, original = await platform_turn(service, sid, OWNER, "unchanged", "role-hold")
        monkeypatch.setattr(
            upper, "runtime", CollaborationRuntime(installed("2", compatible=("1",)))
        )
        with monkeypatch.context() as retired:
            retired.setattr(ai_roles, "ROLES", {})
            assert (await service.lookup_turn(OWNER, "role-hold"))[
                "status"
            ] == "version_hold"
            async with repo.transaction():
                assert not await repo.acquire_leases(
                    runner_id="blocked", ttl_seconds=20
                )
                assert not await repo.claim_commands(claimed_by="blocked")
            stopped = await service.interrupt_user_turn(
                sid, OWNER, None, request_id="role-hold", operation_id=str(uuid4())
            )
            assert stopped["status"] == "cancelled" and not stopped["_wake"]
        async with repo.transaction():
            assert not await repo.acquire_leases(runner_id="resumed", ttl_seconds=20)
            assert not await repo.claim_commands(claimed_by="resumed")
        now = await service.lookup_turn(OWNER, "role-hold")
        assert (
            now["status"] == "cancelled" and now["command_id"] == original["command_id"]
        )
        assert (
            await s.scalar(
                text(
                    "SELECT count(*) FROM workbench_commands WHERE dispatched_at IS NOT NULL"
                )
            )
            == 0
        )
        assert not await s.scalar(text("SELECT count(*) FROM workbench_calls"))


async def test_changed_definition_after_claim_blocks_mark_sent(db, monkeypatch):
    _, _, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        service = SessionService(repo)
        _, receipt = await platform_turn(
            service, sid, OWNER, "original", "claimed-before-change"
        )
        async with repo.transaction():
            await repo.acquire_leases(runner_id="first", ttl_seconds=20)
            [cmd] = await repo.claim_commands(claimed_by="first")
        monkeypatch.setattr(upper, "runtime", CollaborationRuntime(installed("2")))
        with pytest.raises(StaleStateVersion):
            async with repo.transaction():
                await repo.require_dispatch(cmd, begin=True)
        async with repo.transaction():
            await repo.release_leases(runner_id="first")
            assert await repo.requeue_stale_commands() == 1
            assert not await repo.acquire_leases(runner_id="second", ttl_seconds=20)
            assert not await repo.claim_commands(claimed_by="second")
        assert (await service.lookup_turn(OWNER, "claimed-before-change"))[
            "status"
        ] == "version_hold"
        monkeypatch.setattr(
            upper,
            "runtime",
            CollaborationRuntime(installed("2"), retained=(installed(),)),
        )
        async with repo.transaction():
            await repo.acquire_leases(runner_id="third", ttl_seconds=20)
            [waiting] = await repo.claim_commands(claimed_by="third")
            assert str(waiting["id"]) == str(receipt["command_id"])
            assert waiting["dispatched_at"] is None
            assert cmd["lease_generation"] != waiting["lease_generation"]


@pytest.mark.parametrize("conflict", ["command", "request", "none"])
async def test_ready_with_existing_ack_never_taken_even_on_version_change(
    db, monkeypatch, conflict
):
    _, _, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        service = SessionService(repo)
        _, original = await platform_turn(service, sid, OWNER, "hello", "ack-held")
        async with repo.transaction():
            await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/accepted",
                payload={
                    "turn": {"id": "seen"},
                    "command_id": str(uuid4())
                    if conflict == "command"
                    else str(original["command_id"]),
                    "request_id": "other" if conflict == "request" else "ack-held",
                },
            )
            monkeypatch.setattr(
                upper,
                "runtime",
                CollaborationRuntime(installed("2", compatible=("1",))),
            )
            assert not await repo.acquire_leases(runner_id="no-replay", ttl_seconds=20)
            assert not await repo.claim_commands(claimed_by="no-replay")
        progress = await service.lookup_turn(OWNER, "ack-held")
        if conflict == "none":
            assert progress["status"] == "started" and progress["turn_id"] == "seen"
        else:
            assert (
                progress["status"] == "verification_required"
                and progress["turn_id"] is None
            )
            with pytest.raises(StaleStateVersion):
                await service.interrupt_user_turn(
                    sid, OWNER, None, request_id="ack-held", operation_id=str(uuid4())
                )
            assert not await s.scalar(text("select count(*) from workbench_turn_stops"))


@pytest.mark.parametrize("replace", [False, True])
async def test_turn_override_is_scoped_to_one_recipient_and_original_request(
    db, replace
):
    fake = FakeAppServer()
    await fake.start()
    runner, sb, sid, _ = await _started(db, fake, kind="chat")
    try:
        async with db() as s:
            repo = WorkbenchRepository(s)
            service = SessionService(repo)
            async with repo.transaction():
                row = await register_model(
                    repo,
                    owner_actor_id=OWNER,
                    sandbox_id=sb,
                    provider="kimi",
                    model_names=["kimi-k3", "test-model"],
                )
                await s.execute(
                    text(
                        "update workbench_sandboxes set model_credential_id=:c where id=:s"
                    ),
                    dict(c=row["id"], s=sb),
                )
            preview = await service.preview_turn_models(OWNER, session_id=sid)
            assert [o["model"] for o in preview["options"]] == ["kimi-k3", "test-model"]
            assert preview["inherited"] and preview["inherited"]["model"] == "kimi-k3"
            assert not {"ciphertext", "api_key"}.intersection(preview["options"][0])
            with pytest.raises(NotFound):
                await service.preview_turn_models(OTHER, session_id=sid)
            original = TurnChoice(
                platform_budget=TurnBudget(
                    scene=preview["budget_scene"], currency="CNY", limit="0.10"
                ),
                basis=preview["basis"],
                selected=Selection(
                    credential_id=UUID(str(row["id"])), model="test-model"
                ),
            )
            key = str(uuid4())

            async def submit(choice):
                return await service.accept_user_turn(
                    sid, OWNER, "only one attempt", key, model_choice=choice
                )

            with pytest.raises(ChangedChoice):
                await submit(original.model_copy(update={"basis": "0" * 64}))
            for account, model in [
                (uuid4(), "test-model"),
                (UUID(str(row["id"])), "unlisted"),
            ]:
                with pytest.raises(RoleUnavailable):
                    await submit(
                        TurnChoice(
                            platform_budget=original.platform_budget,
                            basis=original.basis,
                            selected=Selection(credential_id=account, model=model),
                        )
                    )
            _, accepted = await submit(original)
            assert (await submit(original))[1]["command_id"] == accepted["command_id"]
            with pytest.raises(IdempotencyConflict):
                await submit(
                    TurnChoice(
                        basis=original.basis,
                        selected=None,
                        platform_budget=original.platform_budget,
                    )
                )
            if replace:
                async with repo.transaction():
                    other = await register_model(
                        repo,
                        owner_actor_id=OWNER,
                        sandbox_id=sb,
                        provider="kimi",
                        model_names=["kimi-k3", "test-model"],
                    )
                    await s.execute(
                        text(
                            "update workbench_sandboxes set model_credential_id=:c,provision_revision=gen_random_uuid() where id=:s"
                        ),
                        {"s": sb, "c": other["id"]},
                    )
        await runner.run_once()
        turns = [
            r["params"]["model"] for r in fake.requests if r["method"] == "turn/start"
        ]
        assert turns == ([] if replace else ["test-model"])
        async with db() as s:
            repo = WorkbenchRepository(s)
            after = await SessionService(repo).preview_turn_models(
                OWNER, session_id=sid
            )
            assert after["inherited"] and after["inherited"]["model"] == "kimi-k3"
            if replace:
                receipt = await SessionService(repo).lookup_turn(OWNER, key)
                assert receipt["status"] == "cancelled" and not receipt["turn_id"]
                events = await repo.list_record_events(
                    session_id=sid, types=("turn/cancelled",)
                )
                assert [e["payload"]["reason"] for e in events] == [
                    "model_selection_changed"
                ]
            assert after["source"] == "default"
            assert "interactor" not in (await repo.get_prefs(OWNER))["role_bindings"]
    finally:
        await close(runner)
        await fake.close()
