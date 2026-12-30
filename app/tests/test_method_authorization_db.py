"""Real accepted plans, owner confirmation, persisted authority and action approval."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from method_access_support import ACCESS
from resource_support import current_command, decide_current
from sqlalchemy import text
from test_capabilities_db import OWNER, URL, Remote, approval, body, service
from test_execution_plan_db import open_step
from test_method_plans_db import accept, planned_attempt, task
from test_workbench_ledger_db import OTHER
from test_workbench_ledger_db import db as db
from tool_invocation_support import request_call

from app.application.workbench.execution_plan import execution_for_task
from app.application.workbench.ledger import Ledger
from app.application.workbench.method_capabilities import check_runtime_method
from app.application.workbench.resource_permissions import decide_resource
from app.application.workbench.task_runtime import StepAssessment, TaskRuntime
from app.application.workbench.turn import TurnResult
from app.domain.workbench.capabilities import (
    CapabilityError,
    digest,
    tool_key,
)
from app.domain.workbench.engine_observation import Handshake
from app.domain.workbench.engine_release import CODEX_VERSION
from app.domain.workbench.errors import BudgetExhausted, NotFound, StaleStateVersion
from app.domain.workbench.states import AttemptState, TaskState
from app.infrastructure.workbench.repository import (
    SqlWorkbenchStores,
    WorkbenchRepository,
)


async def setup(db):
    tid, sid = await task(db)
    remote = Remote()
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        asset = await svc.library.create_connection(OWNER, body())
        row = await repo.get_task(tid)
        pack = row["pack_snapshot"]
        contract = next(
            unit["contract"]
            for unit in pack["method_units"]
            if unit["contract"]["step_id"] == "inspect"
        )
        contract["access_requirements"] = [ACCESS]
        contract["managed_capabilities"] = {
            "tools": [
                {"url": URL, "name": "send", "requirement_id": ACCESS["requirement_id"]}
            ],
            "skills": [],
        }
        async with repo.transaction():
            await s.execute(
                text(
                    "UPDATE workbench_tasks SET pack_snapshot=cast(:p as jsonb),pack_digest=:d WHERE id=:id"
                ),
                {"p": json.dumps(pack), "d": "sha256:" + digest(pack), "id": tid},
            )
    aid, version = await planned_attempt(db, tid)
    await accept(db, tid, aid, version)
    key = tool_key(asset["id"], "send")
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        view = await svc.choices.selection(OWNER, sid)
        assert view["method"]["permission_status"] == "unconfirmed"
        view = await decide_current(svc, OWNER, view, "grant", tools=[key], skills=[])
        assert view["method"]["permission_status"] == "active"
    opened = await open_step(db, tid)
    async with db() as s:
        repo = WorkbenchRepository(s)
        prepared = await service(repo, remote).turns.prepare(OWNER, sid, scene="method")
        token = prepared["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
    return tid, sid, key, token, remote, opened


async def test_child_identity_and_authority_survive_service_restart(db):
    tid, sid, key, token, remote, opened = await setup(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        staged = await request_call(svc, sid, token, key, {"to": "test@example.test"})
        tool = await repo.capability_call(OWNER, staged["call_id"])
        root = await repo.call_by_key(OWNER, sid, "task:" + tid)
        attempt = await repo.get_attempt(opened["attempt_id"])
        assert tool["parent_call_id"] == attempt["refs"]["method_call_id"] != root["id"]
        child = await repo.method_authorization(OWNER, tool["parent_call_id"])
        assert child["parent_call_id"] == root["id"]
        assert child["grants"][0]["delegable"] is False
        assert child["grants"][0]["recipient_call_id"] == child["call_id"]
        recorded_child = await repo.call_by_key(
            OWNER,
            sid,
            (
                await s.scalar(
                    text("SELECT call_key FROM workbench_calls WHERE id=:id"),
                    {"id": child["call_id"]},
                )
            ),
        )
        assert recorded_child["status"] == "waiting"
        # Reading/authorizing a resource does not require passing it as a value.
        assert attempt["input_artifact_versions"] == []
        assert child["grants"][0]["requirement"]["resources"][0]["values"] == [
            "test@example.test"
        ]
        assert await repo.method_authorization(OTHER, child["call_id"]) is None
    async with db() as s:
        repo = WorkbenchRepository(s)
        result = await service(repo, remote).actions.decide(
            OWNER, tool["id"], approval(tool)
        )
        assert result["status"] == "succeeded"
        assert len(remote.calls) == 1


async def test_expired_child_needs_explicit_reconfirmation_not_parent_renewal(db):
    tid, sid, key, _, remote, opened = await setup(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        attempt = await repo.get_attempt(opened["attempt_id"])
        child_id = attempt["refs"]["method_call_id"]
        async with repo.transaction():
            child = await repo.method_authorization(OWNER, child_id, lock=True)
            before = child["revision"]
            child["revision"] += 1
            child["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            await repo.save_method_authorization(OWNER, sid, child, previous=before)
        view = await svc.choices.selection(OWNER, sid)
        assert view["method"]["permission_status"] == "expired"
        with pytest.raises(CapabilityError):
            await svc.turns.prepare(OWNER, sid, scene="method")
        # No operation was dispatched. Finish this failed attempt through the
        # existing ledger, then explicitly confirm before a new attempt opens.
        await Ledger(repo).attempt_transition(
            opened["attempt_id"],
            AttemptState.FAILED,
            failure_code="authorization_expired",
        )
        view = await svc.choices.selection(OWNER, sid)
        await decide_current(svc, OWNER, view, "grant", tools=[key], skills=[])
        renewed = await repo.method_authorization(OWNER, child_id)
        assert renewed["revision"] == child["revision"] + 1
        assert datetime.fromisoformat(renewed["expires_at"]) > datetime.now(UTC)
    retried = await open_step(db, tid)
    async with db() as s:
        repo = WorkbenchRepository(s)
        attempt = await repo.get_attempt(retried["attempt_id"])
        assert attempt["refs"]["method_call_id"] == child_id
        assert retried["attempt_id"] != opened["attempt_id"]
        await service(repo, remote).turns.prepare(OWNER, sid, scene="method")
        row = (
            (
                await s.execute(
                    text("SELECT status,attempt_id FROM workbench_calls WHERE id=:id"),
                    {"id": child_id},
                )
            )
            .mappings()
            .one()
        )
        assert (
            row["status"] == "created"
            and str(row["attempt_id"]) == retried["attempt_id"]
        )
        assert not remote.calls


@pytest.mark.parametrize(
    "change", ["revoked", "expired", "narrowed", "recipient_removed", "foreign_parent"]
)
async def test_pending_action_rechecks_live_parent_after_restart(db, change):
    tid, sid, key, token, remote, _ = await setup(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        staged = await request_call(svc, sid, token, key, {"to": "test@example.test"})
        call = await repo.capability_call(OWNER, staged["call_id"])
        root = await repo.call_by_key(OWNER, sid, "task:" + tid)
        async with repo.transaction():
            auth = await repo.method_authorization(OWNER, root["id"], lock=True)
            before = auth["revision"]
            auth["revision"] += 1
            if change == "revoked":
                auth["revoked"] = True
            elif change == "expired":
                auth["expires_at"] = (
                    datetime.now(UTC) - timedelta(seconds=1)
                ).isoformat()
            elif change == "narrowed":
                auth["grants"][0]["requirement"]["resources"][0]["values"] = [
                    "another@example.test"
                ]
            elif change == "recipient_removed":
                auth["grants"][0]["recipient_call_id"] = None
            else:
                selection = await repo.capability_selection(OWNER, sid, lock=True)
                selection["runtime"]["method"]["call_id"] = root["id"]
                await repo.capability_runtime(OWNER, sid, selection["runtime"])
            await repo.save_method_authorization(OWNER, sid, auth, previous=before)
    async with db() as s:
        repo = WorkbenchRepository(s)
        with pytest.raises(CapabilityError):
            await service(repo, remote).actions.decide(
                OWNER, call["id"], approval(call)
            )
        assert not remote.calls
        assert (await repo.capability_call(OWNER, call["id"]))[
            "status"
        ] == "awaiting_approval"


async def test_revoke_is_owned_and_transactional_and_keeps_completed_evidence(db):
    _, sid, key, token, remote, _ = await setup(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        staged = await request_call(svc, sid, token, key, {"to": "test@example.test"})
        call = await repo.capability_call(OWNER, staged["call_id"])
        await svc.actions.decide(OWNER, call["id"], approval(call))
        view = await svc.choices.selection(OWNER, sid)
        tid = view["method"]["task_id"]
        cmd = await current_command(svc, OWNER, tid, "withdraw")
        with pytest.raises(NotFound):
            await decide_resource(svc, OTHER, tid, cmd)
        with pytest.raises(StaleStateVersion):
            await decide_resource(
                svc, OWNER, tid, cmd.model_copy(update={"revision": "0" * 64})
            )
        assert (await svc.choices.selection(OWNER, sid))["method"][
            "permission_status"
        ] == "active"
        await decide_resource(svc, OWNER, tid, cmd)
        revoked = await svc.choices.selection(OWNER, sid)
        assert revoked["method"]["permission_status"] == "revoked"
        assert (await repo.capability_call(OWNER, call["id"]))["status"] == "succeeded"
        assert len(remote.calls) == 1
        selected = await repo.capability_selection(OWNER, sid)
        with pytest.raises(CapabilityError):
            await check_runtime_method(
                repo, OWNER, await repo.get_session(sid), selected["runtime"]
            )


@pytest.mark.parametrize("outcome", ["pending", "succeeded", "unknown"])
@pytest.mark.parametrize(
    "usage_known,price_known", [(False, False), (True, False), (True, True)]
)
async def test_revoke_stops_settles_and_waits_for_explicit_reconfirmation(
    db, outcome, usage_known, price_known
):
    pending = outcome == "pending"
    tid, sid, key, token, remote, opened = await setup(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        staged = await request_call(svc, sid, token, key, {"to": "test@example.test"})
        call = await repo.capability_call(OWNER, staged["call_id"])
        if not pending:
            remote.fail = outcome == "unknown"
            await svc.actions.decide(OWNER, call["id"], approval(call))
        selection = await svc.choices.selection(OWNER, sid)
        revoked = await decide_current(
            svc,
            OWNER,
            selection,
            "withdraw",
        )
        assert not revoked["editable"]  # The old turn has not confirmed its stop.
        before = await repo.get_task(tid)
        used_before = Decimal(before["budget"]["used"])
        view = await execution_for_task(repo, before)
        attempt = await repo.get_attempt(opened["attempt_id"])
        child_id = attempt["refs"]["method_call_id"]
        assert attempt["refs"]["permission_revocation"]
    task_runtime = TaskRuntime(SqlWorkbenchStores(db), SimpleNamespace())
    result = TurnResult(
        turn_id=attempt["refs"]["runtime_turn_id"],
        final_text="Untrusted partial output",
        tokens={},
        cost=Decimal("0.01") if price_known else None,
        usage_known=usage_known,
        interrupted=True,
        permission_failure="revoked",
    )
    for _ in range(2):  # A replay settles cost once and retains the same wait.
        assert (
            await task_runtime._settle_step(
                tid,
                opened["attempt_id"],
                view,
                view.pack.step(0),
                result,
                StepAssessment(),
                0,
                None,
            )
            == TaskState.WAITING
        )
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        row = await repo.get_task(tid)
        assert row["current_step"] == 0
        assert Decimal(row["budget"]["used"]) == used_before
        attempt = await repo.get_attempt(opened["attempt_id"])
        assert attempt["failure_code"] == "method_permission_revoked"
        assert attempt["status"] == AttemptState.FAILED
        assert attempt["refs"].get("usage_pending")
        # Incremental usage never proves the final interrupted-turn cost.
        wait_record = await repo.get_interaction(str(row["active_interaction_id"]))
        assert "费用待核对" in wait_record["prompt"]["question"]
        assert result.turn_id not in attempt["turn_ids"]
        old_interaction = await repo.get_interaction(call["interaction_id"])
        assert old_interaction["status"] == ("cancelled" if pending else "consumed")
        calls = await svc.actions.calls(OWNER, sid)
        original = next(c for c in calls if c["id"] == call["id"])
        assert original["status"] == ("expired" if pending else outcome)
        selection = await svc.choices.selection(OWNER, sid)
        assert not selection["editable"]
        assert selection["method"]["permission_status"] == "revoked"
        if outcome == "unknown":
            with pytest.raises(CapabilityError):
                await decide_current(svc, OWNER, selection, "grant", tools=[key])
            assert (await repo.get_task(tid))["state"] == TaskState.WAITING
            assert len(remote.calls) == 1
            return
        await decide_current(svc, OWNER, selection, "grant", tools=[key])
        assert (await repo.get_task(tid))["state"] == TaskState.QUEUED
        assert (await repo.get_interaction(str(row["active_interaction_id"])))[
            "status"
        ] == "consumed"
    # Renewed permission cannot clear unbounded interrupted-turn usage.
    with pytest.raises(BudgetExhausted):
        await open_step(db, tid)
    async with db() as s:
        repo = WorkbenchRepository(s)
        assert (await repo.get_task(tid))["active_attempt_id"] is None
        assert (await repo.commission_budget(tid)).blocked
        meter = Ledger(repo).turn_meter
        for _ in range(2):
            await meter.record_late_cost(
                tid,
                attempt_id=opened["attempt_id"],
                turn_id=result.turn_id,
                consumed=Decimal("0.01"),
                tokens={"input": 1},
            )
        assert Decimal(
            (await repo.get_task(tid))["budget"]["used"]
        ) == used_before + Decimal("0.01")
        assert not (await repo.commission_budget(tid)).blocked
    retried = await open_step(db, tid)
    async with db() as s:
        repo = WorkbenchRepository(s)
        attempt = await repo.get_attempt(retried["attempt_id"])
        assert retried["attempt_id"] != opened["attempt_id"]
        assert attempt["refs"]["method_call_id"] == child_id
        assert "permission_revocation" not in attempt["refs"]
        await service(repo, remote).turns.prepare(OWNER, sid, scene="method")
        assert len(remote.calls) == (0 if pending else 1)


async def test_unconfirmed_permission_stop_cannot_offer_a_retry(db):
    tid, sid, _, _, remote, opened = await setup(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        selection = await svc.choices.selection(OWNER, sid)
        await decide_current(
            svc,
            OWNER,
            selection,
            "withdraw",
        )
        view = await execution_for_task(repo, await repo.get_task(tid))
    task_runtime = TaskRuntime(SqlWorkbenchStores(db), SimpleNamespace())
    result = TurnResult(
        turn_id="unconfirmed-permission-turn",
        final_text=None,
        tokens={},
        permission_stop_unconfirmed=True,
        error="method_permission_revoked: stop not confirmed",
    )
    assert (
        await task_runtime._settle_step(
            tid,
            opened["attempt_id"],
            view,
            view.pack.step(0),
            result,
            StepAssessment(),
            0,
            None,
        )
        == TaskState.FAILED
    )
    async with db() as s:
        repo = WorkbenchRepository(s)
        row = await repo.get_task(tid)
        assert (
            row["original_input"]["client_context"]["turn_open"]["attempt_id"]
            == opened["attempt_id"]
        )
        assert row["active_interaction_id"] is None
        assert not remote.calls


async def test_runner_takeover_expires_call_even_before_approval_deadline(db):
    _, sid, key, token, remote, _ = await setup(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        staged = await request_call(svc, sid, token, key, {"to": "test@example.test"})
        session = await repo.get_session(sid)
        async with repo.transaction():
            await repo.expire_pending_tool_approvals(
                sandbox_id=str(session["sandbox_id"]), reason="runner restarted"
            )
        calls = await svc.actions.calls(OWNER, sid)
        assert (
            next(c for c in calls if c["id"] == staged["call_id"])["status"]
            == "expired"
        )
        assert not remote.calls


@pytest.mark.parametrize("not_started", [False, True])
async def test_revocation_before_dispatch_needs_explicit_not_started_evidence(
    db, not_started
):
    tid, sid, _, _, remote, opened = await setup(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        selection = await svc.choices.selection(OWNER, sid)
        await decide_current(
            svc,
            OWNER,
            selection,
            "withdraw",
        )
        view = await execution_for_task(repo, await repo.get_task(tid))
    result = TurnResult(
        turn_id=None,
        final_text=None,
        tokens={},
        cost=Decimal("0"),
        error="configuration failed before dispatch"
        if not_started
        else "turn/start response lost",
        not_started=not_started,
        usage_known=not_started,
    )
    task_runtime = TaskRuntime(SqlWorkbenchStores(db), SimpleNamespace())
    state = await task_runtime._settle_step(
        tid,
        opened["attempt_id"],
        view,
        view.pack.step(0),
        result,
        StepAssessment(),
        0,
        None,
    )
    assert state == (TaskState.WAITING if not_started else TaskState.FAILED)
    async with db() as s:
        repo = WorkbenchRepository(s)
        task = await repo.get_task(tid)
        assert bool(task["active_interaction_id"]) is not_started
        assert (
            bool(task["original_input"].get("client_context", {}).get("turn_open"))
            is not not_started
        )
        assert not remote.calls


@pytest.mark.parametrize("not_started", [False, True])
async def test_cancel_after_revocation_preserves_late_unknown_usage(db, not_started):
    tid, sid, _, _, remote, opened = await setup(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        if not not_started:
            from app.application.workbench.commission_control import admit_turn

            async with repo.transaction():
                thread = (await repo.get_session(sid)).get(
                    "thread_id"
                ) or "cancel-thread"
                await repo.set_session_thread(sid, thread)
            assert await admit_turn(
                repo,
                (tid, opened["attempt_id"]),
                thread,
                assignment=None,
                uses_device=False,
                handshake=Handshake.read({"userAgent": f"test/{CODEX_VERSION}"}),
                linked=None,
            )
        selection = await svc.choices.selection(OWNER, sid)
        await decide_current(
            svc,
            OWNER,
            selection,
            "withdraw",
        )
        view = await execution_for_task(repo, await repo.get_task(tid))
        await Ledger(repo).request_cancel(tid, control="runtime", owner_actor_id=OWNER)
        assert (await repo.get_attempt(opened["attempt_id"]))["refs"]["usage_pending"]
        used = Decimal((await repo.get_task(tid))["budget"]["used"])
    result = TurnResult(
        turn_id=None if not_started else "cancelled-turn",
        final_text=None,
        tokens={},
        cost=Decimal("0") if not_started else Decimal("0.01"),
        not_started=not_started,
        usage_known=True,
        permission_stop_unconfirmed=not not_started,
        error="cancel after revoke",
    )
    task_runtime = TaskRuntime(SqlWorkbenchStores(db), SimpleNamespace())
    for _ in range(2):
        assert (
            await task_runtime._settle_step(
                tid,
                opened["attempt_id"],
                view,
                view.pack.step(0),
                result,
                StepAssessment(),
                0,
                None,
            )
            == TaskState.CANCELLED
        )
    async with db() as s:
        repo = WorkbenchRepository(s)
        task = await repo.get_task(tid)
        attempt = await repo.get_attempt(opened["attempt_id"])
        assert Decimal(task["budget"]["used"]) == used
        assert bool(attempt["refs"].get("usage_pending")) is not not_started
        if not not_started:
            assert Decimal(task["budget"]["reserved"]) >= Decimal("0.01")
            assert task["original_input"]["client_context"]["turn_open"]
        else:
            assert not task["original_input"]["client_context"].get("turn_open")
        assert task["active_interaction_id"] is None


@pytest.mark.parametrize("blocked", ["link", "sandbox", None])
async def test_method_admission_binds_only_compatible_engine_evidence(db, blocked):
    from app.application.workbench.commission_control import (
        DeviceUnavailable,
        admit_turn,
    )
    from app.application.workbench.turn_models import RouteWithheld
    from app.domain.workbench.engine_release import ENGINE_REVISION, LINK_VERSION

    tid, sid, _, _, _, opened = await setup(db)
    aid = opened["attempt_id"]
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            thread = (await repo.get_session(sid)).get("thread_id") or "method-first"
            await repo.set_session_thread(sid, thread)
            if blocked == "link":
                await s.execute(
                    text("UPDATE workbench_environments SET codex_version='0.155.1'")
                )
        handshake = Handshake.read(
            {
                "userAgent": "isolated/"
                + ("0.155.1" if blocked == "sandbox" else CODEX_VERSION)
            }
        )

        async def send():
            return await admit_turn(
                repo,
                (tid, aid),
                thread,
                assignment=None,
                uses_device=True,
                handshake=handshake,
                linked=None,
            )

        if blocked:
            with pytest.raises(
                DeviceUnavailable if blocked == "link" else RouteWithheld
            ):
                await send()
            refs = (await repo.get_attempt(aid))["refs"]
            assert "engine_use" not in refs and "native_dispatch_revision" not in refs
        else:
            assert await send()
            refs = (await repo.get_attempt(aid))["refs"]
            assert refs["engine_use"] == {
                "codex": CODEX_VERSION,
                "release": ENGINE_REVISION,
                "link": LINK_VERSION,
                "handshake_at": handshake.at.isoformat(),
            }
