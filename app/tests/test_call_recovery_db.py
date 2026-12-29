"""Queries inspect existing facts, including when the background sweep is offline."""

import asyncio

from call_receipt_support import scan
from observed_method_support import observed_method as observed_method
from sqlalchemy import text
from test_capabilities_db import OWNER, approval, service
from test_method_capabilities_db import setup_method
from test_workbench_ledger_db import db as db
from tool_invocation_support import request_call

from app.application.workbench.formal_method_calls import FormalMethodCalls
from app.application.workbench.runner import Runner
from app.bootstrap.workbench import workbench_stores
from app.infrastructure.workbench.repository import WorkbenchRepository


async def evidence(s):
    return [
        list(
            (
                await s.execute(text(f"select to_jsonb(r) from {table} r order by 1"))
            ).scalars()
        )
        for table in (
            "workbench_tasks",
            "workbench_interactions",
            "workbench_calls",
            "workbench_attempts",
            "workbench_commands",
            "workbench_session_events",
            "workbench_budget_ledger",
        )
    ]


async def expire(s, iid):
    await s.execute(
        text(
            "update workbench_interactions set expires_at=now()-interval '1 minute' where id=:id"
        ),
        {"id": iid},
    )
    await s.commit()


async def test_task_poll_cannot_advance_owner_wait_but_worker_advances_once(db):
    sid, tid, _, _, _, _, key, token, remote = await setup_method(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        caps = service(repo, remote)
        item = await request_call(caps, sid, token, key, {"to": "test@example.test"})
        cid = item["call_id"]
        original = await repo.capability_call(OWNER, cid)
        await expire(s, original["interaction_id"])
        before = await evidence(s)
        for _ in range(2):
            result = await caps.actions.method_call_result(sid, token, cid)
            assert result["status"] == "expired"
            [shown] = await caps.actions.calls(OWNER, sid, cid)
            assert shown["status"] == "expired"
            assert (await repo.get_task(tid))["state"] == "WAITING"
        assert before == await evidence(s)
        await s.rollback()
        await asyncio.gather(scan(db), scan(db))
        assert (await repo.get_task(tid))["state"] == "RUNNING"
        assert (await repo.capability_call(OWNER, cid))["status"] == "expired"
        assert (await repo.get_interaction(original["interaction_id"]))[
            "status"
        ] == "expired"
        settled = await evidence(s)
        await s.rollback()
        await scan(db)
        assert settled == await evidence(s)
        assert not remote.calls


async def test_formal_history_is_read_only_and_background_expires_the_original_pair(
    db, observed_method
):
    factory, remote, sid, body, _, _ = observed_method
    async with db() as s:
        repo = WorkbenchRepository(s)
        formal = FormalMethodCalls(factory(repo))
        request = await formal.status(OWNER, sid, body.request_id)
        await expire(s, request["call"]["interaction_id"])
        before = await evidence(s)
        for _ in range(2):
            item = await formal.status(OWNER, sid, body.request_id)
            assert item["status"] == item["call"]["status"] == "expired"
            assert [item] == await formal.list_calls(OWNER, sid)
        assert before == await evidence(s)
        await s.rollback()
        runner = Runner(
            workbench_stores(db), connector=None, publisher=None, runner_id="receipts"
        )
        await runner.run_once()
        assert runner.call_receipts
        await runner.call_receipts
        assert (
            await repo.call_by_key(OWNER, sid, "formal-session:" + str(body.request_id))
        )["status"] == "expired"
        assert (await repo.capability_call(OWNER, request["call"]["id"]))[
            "status"
        ] == "expired"
        assert not remote.calls


async def test_late_approved_reply_settles_the_same_call_after_timeout_without_another_send(
    db, monkeypatch, observed_method
):
    factory, remote, sid, body, _, _ = observed_method
    original = remote.call
    async with db() as s:
        repo = WorkbenchRepository(s)
        formal = FormalMethodCalls(factory(repo))
        request = await formal.status(OWNER, sid, body.request_id)
        child = request["call"]

        async def delayed(*args):
            async with db() as check:
                await check.execute(
                    text(
                        "UPDATE workbench_calls SET updated_at=now()-interval '3 minutes' WHERE id=:id"
                    ),
                    {"id": child["id"]},
                )
                await check.commit()
                await scan(db)
                other = WorkbenchRepository(check)
                assert (await other.capability_call(OWNER, child["id"]))[
                    "status"
                ] == "unknown"
                assert (
                    await other.call_by_key(
                        OWNER, sid, "formal-session:" + str(body.request_id)
                    )
                )["status"] == "unknown"
            return await original(*args)

        monkeypatch.setattr(remote, "call", delayed)
        result = await formal.decide(OWNER, child["id"], approval(child))
        assert result["status"] == result["call"]["status"] == "succeeded"
        assert (
            await repo.call_by_key(OWNER, sid, "formal-session:" + str(body.request_id))
        )["status"] == "succeeded"
        assert await formal.status(OWNER, sid, body.request_id) == result
        assert len(remote.calls) == 1


async def test_trial_retention_migration_blocks_loss_and_checks_exact_case_mapping(db):
    import pytest
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from call_receipt_support import trial
    from sqlalchemy.exc import DBAPIError
    from test_calls_db import migration
    from test_workbench_ledger_db import seed

    from app.domain.workbench.errors import TestCleanupPending

    module = migration("20261216_0098_trial_receipts.py")

    def apply(sync, operation):
        with Operations.context(MigrationContext.configure(sync)):
            operation()

    _, _, sid = await seed(db)
    async with db() as s:
        conn = await s.connection()
        await conn.run_sync(apply, module.downgrade)
        await conn.run_sync(apply, module.upgrade)
        await s.commit()
        repo = WorkbenchRepository(s)
        await trial(repo, sid)
        async with repo.transaction():
            await s.execute(
                text("update workbench_sessions set origin=null where id=:s"),
                {"s": sid},
            )
        with pytest.raises(TestCleanupPending):
            async with repo.transaction():
                await repo.purge_test_run(sid)
        assert await repo.get_session(sid)
        async with repo.transaction():
            await s.execute(
                text("update workbench_sessions set origin='knowlab-test' where id=:s"),
                {"s": sid},
            )
            await repo.purge_test_run(sid)
        with pytest.raises(DBAPIError, match="Trial receipts must remain accessible"):
            await (await s.connection()).run_sync(apply, module.downgrade)
        await s.rollback()
        assert await s.scalar(
            text(
                "select retained_receipt is not null from workbench_test_cases where run_id=:s"
            ),
            {"s": sid},
        )


async def test_cleanup_requires_exact_project_owner_and_case_and_keeps_shared_projects(
    db,
):
    import pytest
    from call_receipt_support import trial
    from test_workbench_ledger_db import seed

    from app.domain.workbench.errors import TestCleanupPending

    _, _, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        await trial(repo, sid)
        p = (await repo.get_session(sid))["project_id"]
        for sql in (
            "update workbench_test_runs set owner_subject='someone-else'",
            "update workbench_projects set purpose='user'",
            "update workbench_test_cases set project_id=null",
        ):
            with pytest.raises(TestCleanupPending):
                async with repo.transaction():
                    await s.execute(text(sql))
                    await repo.purge_test_run(sid)
            assert await s.scalar(text("select count(*) from workbench_sessions")) == 1
            assert (
                await s.scalar(
                    text("select retained_receipt from workbench_test_cases")
                )
                is None
            )
        async with repo.transaction():
            first = await repo.get_session(sid)
            second = await repo.create_session(
                owner_actor_id=str(first["owner_actor_id"]),
                environment_id=str(first["environment_id"]),
                sandbox_id=str(first["sandbox_id"]),
                project_root=first["project_root"],
                agent_target=first["agent_target"],
                kind="expert",
                project_id=str(p),
                origin="knowlab-test",
            )
            await repo.purge_test_run(sid)
        assert await repo.get_session(second)
        assert (await repo.get_project(str(p)))["archived_at"] is None


async def test_retired_permissions_reject_old_writers_changes_and_reactivation(db):
    import pytest
    from retired_grant_fixture import change_schema, previous_grant
    from sqlalchemy.exc import DBAPIError
    from test_workbench_ledger_db import OWNER, seed

    _, _, sid = await seed(db)
    async with db() as s:
        async with s.begin():
            await previous_grant(s, sid, None, "file_change_in_project", OWNER)
        for query in (
            "DELETE FROM workbench_tool_grants",
            "UPDATE workbench_retired_grant_evidence SET category='another'",
            "TRUNCATE workbench_retired_grant_evidence",
            "DELETE FROM workbench_retired_grant_evidence",
            "INSERT INTO workbench_retired_grant_evidence DEFAULT VALUES",
        ):
            with pytest.raises(DBAPIError):
                async with s.begin():
                    await s.execute(text(query))
        with pytest.raises(RuntimeError, match="Keep retired decisions"):
            async with s.begin():
                await (await s.connection()).run_sync(change_schema, "downgrade")
        assert (
            await s.scalar(
                text("SELECT count(*) FROM workbench_retired_grant_evidence")
            )
            == 1
        )
