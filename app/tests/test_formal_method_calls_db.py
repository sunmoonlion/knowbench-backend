"""Real admitted versions used in normal conversations, with synthetic MCP only."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from observed_method_support import observed_method as observed_method
from sqlalchemy import text
from test_capabilities_db import OWNER, approval
from test_workbench_ledger_db import OTHER
from test_workbench_ledger_db import db as db  # noqa: F401

from app.application.workbench.formal_method_calls import FormalMethodCalls
from app.application.workbench.formal_methods import FormalMethods
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import Forbidden, NotFound
from app.domain.workbench.formal_method_calls import (
    FormalMethodCallRequest,
    FormalMethodInvocation,
)
from app.domain.workbench.method_authorization import MethodAuthorization
from app.infrastructure.workbench.repository import WorkbenchRepository


def test_runtime_request_bounds_its_inputs():
    import json
    from pathlib import Path

    sample = json.loads(
        (
            Path(__file__).parents[1] / "contracts" / "capabilities-v1.samples.json"
        ).read_text()
    )["FormalMethodInvocation"]
    fields = {str(i): True for i in range(100)}
    values = {"request_id": uuid4(), "reference": sample["reference"], "values": fields}
    FormalMethodCallRequest.model_validate(values)
    with pytest.raises(ValueError):
        FormalMethodCallRequest.model_validate(
            {**values, "values": {**fields, "extra": True}}
        )


async def test_concurrent_replies_dispatch_only_one_observed_call(db, observed_method):
    factory, remote, sid, body, _, _ = observed_method
    async with db() as s:
        formal = FormalMethodCalls(factory(WorkbenchRepository(s)))
        one = await formal.status(OWNER, sid, body.request_id)
        assert not hasattr(formal, "request")
        assert one["call"]["detail"]["execution_kind"] == "formal_method_model"

    async def decide():
        async with db() as s:
            return await FormalMethodCalls(factory(WorkbenchRepository(s))).decide(
                OWNER, one["call"]["id"], approval(one["call"])
            )

    decisions = await asyncio.gather(decide(), decide(), return_exceptions=True)
    statuses = []
    for decision in decisions:
        assert not isinstance(decision, BaseException), decisions
        statuses.append(decision["status"])
    assert set(statuses) <= {"pending_dispatch", "dispatching", "succeeded"}
    assert "succeeded" in statuses
    assert len(remote.calls) == 1


async def test_separate_observed_calls_with_identical_inputs_have_independent_approvals(
    db,
):
    from formal_session_model_support import (
        setup,
        shutdown,
        start_turn,
        wait_call,
        wait_completed,
    )

    _, factory, remote, sid, _, fake, runner = await setup(db)
    fake.twice = True
    try:
        await start_turn(db, runner, sid)
        first = await wait_call(db, sid)
        assert first is not None
        async with db() as s:
            service = FormalMethodCalls(factory(WorkbenchRepository(s)))
            await service.decide(OWNER, first["id"], approval(first))
            for _ in range(250):
                records = await service.list_calls(OWNER, sid)
                if len(records) == 2:
                    break
                await asyncio.sleep(0.02)
            assert len(records) == 2 and len(remote.calls) == 1
            [second] = [r["call"] for r in records if r["call"]["id"] != first["id"]]
            assert (
                second["status"] == "awaiting_approval"
                and second["interaction_id"] != first["interaction_id"]
            )
            await service.decide(OWNER, second["id"], approval(second))
        await wait_completed(db, sid)
        assert len(remote.calls) == 2
    finally:
        await shutdown(runner, fake)


@pytest.mark.parametrize(
    "change",
    [
        "source",
        "policy",
        "license",
        "archived",
        "wheel",
        "arguments",
        "root_reference",
        "revoked",
    ],
)
async def test_approval_rechecks_exact_current_authority(db, change, observed_method):
    factory, remote, sid, body, _, asset = observed_method
    async with db() as s:
        repo = WorkbenchRepository(s)
        caps = factory(repo)
        svc = FormalMethodCalls(caps)
        requested = await svc.status(OWNER, sid, body.request_id)
        child = requested["call"]
        if change == "policy":
            from app.domain.workbench.tool_operations import OperationCatalog

            caps.operations = OperationCatalog(())
            svc = FormalMethodCalls(caps)
        elif change == "license":
            caps.formal_sources = FormalMethods(repo, source_licenses=())
            svc = FormalMethodCalls(caps)
        else:
            async with repo.transaction():
                if change == "source":
                    await s.execute(
                        text(
                            "UPDATE workbench_capability_assets SET revision=revision+1 WHERE id=:id"
                        ),
                        {"id": asset["id"]},
                    )
                elif change == "archived":
                    await repo.archive_session(sid, archived=True)
                elif change == "wheel":
                    await s.execute(
                        text(
                            "UPDATE workbench_sessions SET wheel='runtime' WHERE id=:id"
                        ),
                        {"id": sid},
                    )
                elif change == "arguments":
                    raw = await repo.capability_call(OWNER, child["id"])
                    raw["detail"]["arguments"] = {"to": "different@example.test"}
                    await repo.update_call(
                        OWNER, child["id"], raw["status"], raw["detail"]
                    )
                elif change == "root_reference":
                    root = await repo.call_by_key(
                        OWNER, sid, "formal-session:" + str(body.request_id)
                    )
                    assert root is not None
                    root["detail"]["request"]["reference"]["version"] = 2
                    await repo.update_call(
                        OWNER, root["id"], root["status"], root["detail"]
                    )
                elif change == "revoked":
                    auth = MethodAuthorization(
                        call_id=requested["method_call_id"],
                        revision=1,
                        parent_call_id=None,
                        parent_revision=None,
                        method_id=str(body.reference.method_id),
                        revoked=True,
                        expires_at=datetime.now(UTC) + timedelta(minutes=5),
                        grants=(),
                    )
                    await repo.save_method_authorization(
                        OWNER, sid, auth.model_dump(mode="json"), previous=0
                    )
        with pytest.raises((CapabilityError, Forbidden)):
            await svc.decide(OWNER, child["id"], approval(child))
        assert not remote.calls
        assert (await repo.get_interaction(child["interaction_id"]))[
            "status"
        ] == "pending"


async def test_unknown_outcome_is_retained_without_replay(db, observed_method):
    factory, remote, sid, body, _, _ = observed_method
    remote.fail = True
    async with db() as s:
        svc = FormalMethodCalls(factory(WorkbenchRepository(s)))
        requested = await svc.status(OWNER, sid, body.request_id)
        result = await svc.decide(
            OWNER, requested["call"]["id"], approval(requested["call"])
        )
        assert result["status"] == "unknown" and result["outputs"] is None
        assert await svc.status(OWNER, sid, body.request_id) == result
        assert (
            await svc.decide(
                OWNER, requested["call"]["id"], approval(requested["call"])
            )
            == result
        )
        assert len(remote.calls) == 1


@pytest.mark.parametrize("returned", [{"unexpected": True}, {"receipt": "x" * 64000}])
async def test_typed_failure_retains_raw_external_success(
    db, monkeypatch, returned, observed_method
):
    factory, remote, sid, body, _, _ = observed_method
    original = remote.call

    async def invalid(*args):
        result = await original(*args)
        return {**result, "structuredContent": returned}

    monkeypatch.setattr(remote, "call", invalid)
    async with db() as s:
        svc = FormalMethodCalls(factory(WorkbenchRepository(s)))
        requested = await svc.status(OWNER, sid, body.request_id)
        result = await svc.decide(
            OWNER, requested["call"]["id"], approval(requested["call"])
        )
        FormalMethodInvocation.model_validate(result)
        assert result["status"] == "failed" and result["call"]["status"] == "succeeded"
        assert result["outputs"] is None and "not rolled back" in result["detail"]


async def test_catalog_hides_a_session_archived_during_qualification(
    db, monkeypatch, observed_method
):
    factory, remote, sid, *_ = observed_method
    async with db() as session:
        caps = factory(WorkbenchRepository(session))
        qualified = caps.choices.eligible_formal_refs

        async def archive(owner, references):
            async with db() as writer, writer.begin():
                await writer.execute(text("SET LOCAL lock_timeout='2s'"))
                await WorkbenchRepository(writer).archive_session(sid, archived=True)
            return await qualified(owner, references)

        monkeypatch.setattr(caps.choices, "eligible_formal_refs", archive)
        with pytest.raises(CapabilityError, match="active user-controlled"):
            await FormalMethodCalls(caps).catalog(OWNER, sid)
        assert not remote.calls


async def test_owner_only_history_and_current_session_gate(db, observed_method):
    factory, remote, sid, body, _, _ = observed_method
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = FormalMethodCalls(factory(repo))
        requested = await svc.status(OWNER, sid, body.request_id)
        with pytest.raises(NotFound):
            await svc.status(OTHER, sid, body.request_id)
        with pytest.raises(NotFound):
            await svc.decide(
                OTHER, requested["call"]["id"], approval(requested["call"])
            )
        await svc.decide(
            OWNER, requested["call"]["id"], approval(requested["call"], "decline")
        )
        async with repo.transaction():
            await repo.archive_session(sid, archived=True)
        assert (await svc.status(OWNER, sid, body.request_id))["status"] == "declined"
        with pytest.raises(CapabilityError):
            await svc.catalog(OWNER, sid)
        assert not remote.calls


async def test_runner_restart_expires_pending_model_approval(db, observed_method):
    factory, remote, sid, body, _, _ = observed_method
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = FormalMethodCalls(factory(repo))
        requested = await svc.status(OWNER, sid, body.request_id)
        session = await repo.get_session(sid)
        async with repo.transaction():
            await repo.expire_pending_tool_approvals(
                sandbox_id=str(session["sandbox_id"]), reason="model runner restarted"
            )
        interaction = await repo.get_interaction(requested["call"]["interaction_id"])
        assert interaction["status"] != "pending"
        assert not remote.calls


async def test_lost_committed_dispatch_recovers_unknown_without_authority_refresh(
    db, monkeypatch, observed_method
):
    factory, remote, sid, body, _, asset = observed_method
    async with db() as s:
        repo = WorkbenchRepository(s)
        caps = factory(repo)
        svc = FormalMethodCalls(caps)
        requested = await svc.status(OWNER, sid, body.request_id)

        async def lost(*args):
            raise RuntimeError("lost after committed dispatch")

        monkeypatch.setattr(caps.delivery, "send", lost)
        with pytest.raises(RuntimeError, match="lost after"):
            await svc.decide(
                OWNER, requested["call"]["id"], approval(requested["call"])
            )
        async with repo.transaction():
            await s.execute(
                text(
                    "UPDATE workbench_calls SET updated_at=now()-interval '3 minutes' WHERE id=:id"
                ),
                {"id": requested["call"]["id"]},
            )
            await s.execute(
                text(
                    "UPDATE workbench_capability_assets SET status='disabled' WHERE id=:id"
                ),
                {"id": asset["id"]},
            )
        from call_receipt_support import scan

        await scan(db)
        recovered = await FormalMethodCalls(factory(repo)).status(
            OWNER, sid, body.request_id
        )
        assert recovered["status"] == "unknown" and not remote.calls


async def test_session_approval_needs_current_listing_at_decision_and_dispatch(
    db, monkeypatch, observed_method
):
    from formal_method_use_support import TestListings

    factory, remote, sid, body, frozen, _ = observed_method
    async with db() as session:
        caps = factory(WorkbenchRepository(session))
        svc = FormalMethodCalls(caps)
        caps.formal_market = TestListings([])
        assert await svc.catalog(OWNER, sid) == {"items": []}
        waiting = await svc.status(OWNER, sid, body.request_id)
        child = waiting["call"]
        with pytest.raises((CapabilityError, Forbidden)):
            await svc.decide(OWNER, child["id"], approval(child))
        assert not remote.calls
        caps.formal_market = TestListings([frozen])
        before_send = caps.delivery.check_before_send

        async def withdraw_then_check(*args):
            caps.formal_market.versions.clear()
            await before_send(*args)

        monkeypatch.setattr(caps.delivery, "check_before_send", withdraw_then_check)
        failed = await svc.decide(OWNER, child["id"], approval(child))
        assert failed["status"] == "failed" and not remote.calls


async def test_self_review_samples_for_registered_versions_outlive_temporary_case_files(
    db,
):
    from datetime import UTC, datetime, timedelta

    from formal_method_use_support import admitted

    from app.application.workbench.test_runs import KnowbotTestConductor
    from app.bootstrap.workbench import workbench_stores

    frozen, _, _, factory, _ = await admitted(db)
    async with db() as session:
        service = factory(WorkbenchRepository(session)).formal_sources
        before = await service.self_review_outputs("author", frozen.reference)
        assert before["samples"]
        future = datetime.now(UTC) + timedelta(days=31)
        await KnowbotTestConductor(workbench_stores(db), now=lambda: future).cleanup()
        assert await service.self_review_outputs("author", frozen.reference) == before


@pytest.mark.parametrize("action", ["catalog", "approve"])
async def test_remote_qualification_leaves_session_writable(
    db, monkeypatch, action, observed_method
):
    factory, _, sid, body, _, _ = observed_method
    async with db() as session:
        caps = factory(WorkbenchRepository(session))
        calls = FormalMethodCalls(caps)
        if action == "approve":
            staged = await calls.status(OWNER, sid, body.request_id)
            child = await caps.repo.capability_call(OWNER, staged["call"]["id"])
        qualified = caps.choices.eligible_formal_refs

        async def checked(owner, references):
            # The live runner can journal a turn on another connection. Check the
            # caller's own locks, then prove a writer can finish before we return.
            assert not await session.scalar(
                text("""
                SELECT EXISTS (
                    SELECT FROM pg_locks
                     WHERE pid=pg_backend_pid() AND granted AND locktype='relation'
                       AND relation='workbench_sessions'::regclass AND mode<>'AccessShareLock'
                )
            """)
            )
            async with db() as writer, writer.begin():
                await writer.execute(text("SET LOCAL lock_timeout='2s'"))
                assert await writer.scalar(
                    text("SELECT id FROM workbench_sessions WHERE id=:id FOR UPDATE"),
                    {"id": sid},
                )
            return await qualified(owner, references)

        monkeypatch.setattr(caps.choices, "eligible_formal_refs", checked)
        if action == "catalog":
            assert (await calls.catalog(OWNER, sid))["items"]
        else:
            await calls.decide(OWNER, child["id"], approval(child))
