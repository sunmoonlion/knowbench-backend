"""Independent API/Runner stores share one allowance and one dispatch claim."""

import asyncio

import pytest
from sqlalchemy import text
from test_capabilities_db import OWNER, approval, prepared, service
from test_script_capacity_db import due
from test_workbench_ledger_db import db as db
from tool_invocation_support import recover_approved, request_call

from app.domain.workbench.upstream_capacity import Upstream
from app.infrastructure.workbench.repository import WorkbenchRepository


def test_capacity_keys_ignore_labels_endpoints_and_token_rotation():
    def keys(host, path, subject, label):
        asset = {
            "id": "connection",
            "detail": {
                "url": f"https://{host}/{path}",
                "auth": "oauth",
                "account_label": label,
                "oauth": {"account_id": subject},
            },
        }
        return Upstream.from_connection(asset, OWNER)

    first = keys("Supply.Example.test", "search", "verified", "one")
    assert first == keys("supply.example.test.", "stats", "verified", "two")
    assert first != keys("supply.example.test", "search", "different", "one")
    assert first != keys("other.example.test", "search", "verified", "one")
    assert "verified" not in first.account


@pytest.mark.parametrize("action", ["available", "withdraw", "cancel"])
async def test_slow_call_queues_only_unsent_approval_and_rechecks_authority(
    db, monkeypatch, action
):
    sid, _, key, token, remote = await prepared(db)
    entered, finish = asyncio.Event(), asyncio.Event()
    deliver = remote.call

    async def delayed(url, bearer, name, arguments):
        entered.set()
        await finish.wait()
        return await deliver(url, bearer, name, arguments)

    monkeypatch.setattr(remote, "call", delayed)

    async def submit(label):
        async with db() as s:
            svc = service(WorkbenchRepository(s), remote)
            request = await request_call(
                svc, sid, token, key, {"to": label + "@example.test"}, call_id=label
            )
            call = await svc.repo.capability_call(OWNER, request["call_id"])
            return await svc.actions.decide(OWNER, call["id"], approval(call))

    active = asyncio.create_task(submit("first"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        waiting = await asyncio.wait_for(submit("second"), 5)
        assert waiting["status"] == "pending_dispatch"
        assert waiting["queue_control"] == "cancel_wait"
        cid = waiting["id"]
        async with db() as s:
            repo = WorkbenchRepository(s)
            call = await repo.capability_call(OWNER, cid)
            assert call["receipt_problem"] == "upstream_capacity"
            assert not await repo.pending_dispatches()
            assert (await service(repo, remote).delivery.dispatch_approved(OWNER, cid))[
                "status"
            ] == "pending_dispatch"
            assert (
                await s.scalar(text("select count(*) from workbench_upstream_leases"))
                == 1
            )
            assert not remote.calls
            if action == "cancel":
                from test_capabilities_db import OTHER

                from app.domain.workbench.errors import NotFound

                delivery = service(repo, remote).delivery
                with pytest.raises(NotFound):
                    await delivery.stop_action(OTHER, cid)
                for _ in range(2):
                    assert (await delivery.stop_action(OWNER, cid))[
                        "status"
                    ] == "not_dispatched"
    finally:
        finish.set()
        first = await active
    assert first["status"] == "succeeded" and len(remote.calls) == 1
    async with db() as s:
        assert not await s.scalar(
            text("select count(*) from workbench_upstream_leases")
        )
        if action == "withdraw":
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                await repo.set_session_thread(sid, "changed-while-queued")
    await due(db, cid)
    withdraw = action != "available"

    async def recover():
        await recover_approved(db, lambda repo: service(repo, remote))

    await asyncio.gather(recover(), recover())
    async with db() as s:
        final = await WorkbenchRepository(s).capability_call(OWNER, cid)
        assert final["status"] == ("not_dispatched" if withdraw else "succeeded")
        assert final["business_decision"] == call["business_decision"]
        assert len(remote.calls) == (1 if withdraw else 2)
        assert not await s.scalar(
            text("select count(*) from workbench_upstream_leases")
        )


async def test_independent_scope_limits_and_expiry_never_reopen_dispatch(db):
    from uuid import uuid4

    from app.domain.workbench.upstream_capacity import BUDGET, Reservation

    sid, asset, key, token, remote = await prepared(db)
    scope = Upstream(str(asset["id"]), "upstream-a", "account-a")
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        ids = []
        for index in range(BUDGET.total + 1):
            call = await request_call(
                svc,
                sid,
                token,
                key,
                {"to": "demo@example.test"},
                call_id=f"test-{index}",
            )
            ids.append(call["call_id"])
        target = ids.pop()
        async with repo.transaction():
            assert (
                await repo.reserve_upstream(OWNER, target, scope)
                == Reservation.OBSOLETE
            )
            await s.execute(
                text(
                    "UPDATE workbench_calls SET status='dispatching' WHERE session_id=:sid AND origin='managed'"
                ),
                {"sid": sid},
            )
        # Each synthetic neighbour occupies just one of the tested dimensions.
        for which, axis, value, limit in (
            ("owner", "owner_actor_id", OWNER, BUDGET.owner),
            ("work", "work_id", sid, BUDGET.work),
            ("provider", "provider_key", scope.provider, BUDGET.provider),
            ("account", "account_key", scope.account, BUDGET.account),
            ("connection", "connection_id", scope.connection, BUDGET.connection),
            ("total", "", None, BUDGET.total),
        ):
            async with repo.transaction():
                for cid in ids[:limit]:
                    slot = {
                        key: str(uuid4())
                        for key in (
                            "owner_actor_id",
                            "work_id",
                            "connection_id",
                            "provider_key",
                            "account_key",
                        )
                    }
                    if axis:
                        slot[axis] = value
                    await s.execute(
                        text("""
                        INSERT INTO workbench_upstream_leases
                        (call_id,owner_actor_id,work_id,connection_id,provider_key,account_key,expires_at)
                        VALUES(:cid,:owner_actor_id,:work_id,:connection_id,:provider_key,:account_key,
                               statement_timestamp()+interval '1 minute')
                    """),
                        dict(slot, cid=cid),
                    )
                assert (
                    await repo.reserve_upstream(OWNER, target, scope)
                    == Reservation.OCCUPIED
                ), which
                await s.execute(
                    text(
                        "UPDATE workbench_upstream_leases SET expires_at=now()-interval '1 second'"
                    )
                )
                assert (
                    await repo.reserve_upstream(OWNER, target, scope)
                    == Reservation.CLAIMED
                ), which
                assert (
                    await repo.reserve_upstream(OWNER, target, scope)
                    == Reservation.OBSOLETE
                )
                await repo.release_upstream(OWNER, target)
                assert not await repo.pending_dispatches()
                assert not await s.scalar(
                    text("select count(*) from workbench_upstream_leases")
                )
        assert not remote.calls


async def test_remembered_read_denied_before_send_is_never_queued(db, monkeypatch):
    from test_connector_approval_scopes_db import (
        READ,
        READ_POLICY,
        Records,
        prompt,
        setup,
    )

    from app.domain.workbench.upstream_capacity import Reservation

    remote = Records()
    sid, _, key, token = await setup(db, remote, READ)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote, operations=(READ_POLICY,))
        args = {"id": "sample", "view": "summary"}
        first = await prompt(svc, sid, token, key, args, "grant")
        await svc.actions.decide(
            OWNER,
            first["id"],
            approval(first).model_copy(update={"remember_read": True}),
        )

        async def occupied(*_):
            return Reservation.OCCUPIED

        monkeypatch.setattr(repo, "reserve_upstream", occupied)
        second = await request_call(svc, sid, token, key, args, call_id="busy")
        call = await repo.capability_call(OWNER, second["call_id"])
        assert call["status"] == "not_dispatched" and not call["interaction_id"]
        assert not await repo.pending_dispatches() and len(remote.calls) == 1


async def test_capacity_downgrade_does_not_erase_an_active_reservation_or_receipt(db):
    import runpy
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    def migrate(session, action):
        module_path = (
            Path(__file__).resolve().parents[1]
            / "alembic/versions/20261230_0173_upstream_capacity.py"
        )
        migration = runpy.run_path(str(module_path))
        with Operations.context(MigrationContext.configure(session.connection())):
            migration[action]()

    sid, asset, key, token, remote = await prepared(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        original = await request_call(
            svc, sid, token, key, {"to": "demo@example.test"}, call_id="migration"
        )
        cid = original["call_id"]
        async with repo.transaction():
            await s.execute(
                text("UPDATE workbench_calls SET status='dispatching' WHERE id=:id"),
                {"id": cid},
            )
            await repo.reserve_upstream(
                OWNER, cid, Upstream(str(asset["id"]), "test", "test")
            )
        with pytest.raises(RuntimeError, match="active MCP"):
            async with repo.transaction():
                await s.run_sync(migrate, "downgrade")
        async with repo.transaction():
            await repo.release_upstream(OWNER, cid)
            await s.run_sync(migrate, "downgrade")
            await s.run_sync(migrate, "upgrade")
        assert (await repo.capability_call(OWNER, cid))["status"] == "dispatching"
        assert not await repo.pending_dispatches() and not remote.calls


async def test_cleanup_failure_keeps_the_original_uncertain_dispatch_trace(
    db, monkeypatch, caplog
):
    from unittest.mock import AsyncMock

    from app.domain.workbench.capabilities import digest

    sid, _, key, token, remote = await prepared(db)
    send = AsyncMock(side_effect=RuntimeError("private-upstream-error"))
    monkeypatch.setattr(remote, "call", send)
    async with db() as session:
        repo = WorkbenchRepository(session)
        monkeypatch.setattr(
            repo,
            "release_upstream",
            AsyncMock(side_effect=TimeoutError("private-lease-error")),
        )
        svc = service(repo, remote)
        request = await request_call(svc, sid, token, key, {"to": "one@example.test"})
        call = await repo.capability_call(OWNER, request["call_id"])
        original = await svc.actions.decide(OWNER, call["id"], approval(call))
        assert original["status"] == "unknown"
        checked = await svc.delivery.dispatch_approved(OWNER, call["id"])
        assert checked["status"] == "unknown"
        send.assert_awaited_once()
        ref = digest(str(call["id"]))[:16]
        assert any(ref in m and "RuntimeError" in m for m in caplog.messages)
        assert any(ref in m and "TimeoutError" in m for m in caplog.messages)
        assert "private-" not in caplog.text


async def test_unavailable_poll_store_preserves_both_causes_and_original_call(caplog):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.application.workbench.approval_recovery import ApprovalRecovery
    from app.domain.workbench.capabilities import digest

    row = {"id": "dispatch-id", "owner_actor_id": "private-owner"}
    dispatch = AsyncMock(side_effect=RuntimeError("private-first"))
    poll = AsyncMock(side_effect=OSError("private-second"))

    @asynccontextmanager
    async def stores():
        yield SimpleNamespace(
            record_call_poll=poll, pending_dispatches=AsyncMock(return_value=[row])
        )

    recovery = ApprovalRecovery(stores)
    await recovery.scan(
        lambda _: SimpleNamespace(delivery=SimpleNamespace(dispatch_approved=dispatch))
    )
    await recovery.drain()
    dispatch.assert_awaited_once_with("private-owner", "dispatch-id")
    poll.assert_awaited_once_with(row, "dispatch_check:RuntimeError", 15)
    assert digest(row["id"])[:16] in caplog.text
    assert "RuntimeError" in caplog.text and "OSError" in caplog.text
    assert "private-" not in caplog.text
