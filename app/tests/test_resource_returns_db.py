"""Commission returns bind the actor, the issued receipt and its exact run."""

from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_capabilities_db import service
from test_formal_method_use_routes_db import application
from test_resource_history_db import populate, search
from test_workbench_ledger_db import OTHER, OWNER
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal

from app.interfaces.http.middleware.auth import get_web_current_user

PATH = "/api/workbench/method-skill-center/returns"


async def issue(http, target):
    res = await http.post(PATH, json=target)
    assert res.status_code == 200, res.text[:210]
    location = res.json()
    assert "no-store" in res.headers["cache-control"]
    assert all(location[k] == v for k, v in target.items())
    assert location["actor_id"] == str(OWNER)
    return PATH + "/" + location["reference"], {
        k: location[k] for k in ["project_id", "session_id", "commission_id"]
    }


async def test_original_receipt_is_bound_to_visible_commission(db):
    sid, task = await populate(db, 2)
    app = application(db, service)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:
        [row] = (await search(http, status="unknown", task_id=task))["items"]
        target = dict(
            task_id=task,
            session_id=sid,
            basis="usage",
            target_id=row["record_id"],
            attempt_id=row["attempt_id"],
        )
        url, params = await issue(http, target)
        for k in params:
            assert (
                await http.get(url, params={**params, k: str(uuid4())})
            ).status_code == 404
        for k in ("task_id", "session_id", "attempt_id", "target_id"):
            assert (
                await http.post(PATH, json={**target, k: str(uuid4())})
            ).status_code == 404
        res = await http.get(url, params=params)
        assert (
            res.status_code == 200
            and "no-store" in res.headers["cache-control"]
            and "private-" not in res.text
        )
        assert (
            res.json()["usage"]["status"] == "unknown" and res.json()["grant"] is None
        )
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await http.get(url, params=params)).status_code == 404
        app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
        async with db.begin() as s:
            await s.execute(
                text("UPDATE workbench_tasks SET state='SUCCEEDED' WHERE id=:id"),
                {"id": task},
            )
        assert (await http.get(url, params=params)).json()["closed"]
        async with db.begin() as s:
            await s.execute(
                text("update workbench_sessions set origin='knowlab-test' where id=:s"),
                {"s": sid},
            )
        assert (await http.get(url, params=params)).status_code == 404


async def test_each_path_is_rechecked_after_withdrawal(db):
    from test_resource_decisions_db import command
    from test_resource_delegation_runtime_db import setup

    from app.application.workbench.resource_permissions import (
        decide_resource,
        resource_page,
    )
    from app.infrastructure.workbench.repository import WorkbenchRepository

    ctx = await setup(db, include_report=True)
    async with (
        db() as s,
        AsyncClient(
            transport=ASGITransport(application(db, ctx.service)),
            base_url="http://testserver",
        ) as http,
    ):
        svc = ctx.service(WorkbenchRepository(s))
        [group] = (await resource_page(svc, OWNER, ctx.tid)).requests
        receipt = await decide_resource(
            svc, OWNER, ctx.tid, command(group, "grant", *group.paths)
        )
        target = dict(
            task_id=ctx.tid,
            session_id=ctx.sid,
            basis="decision",
            target_id=str(receipt.operation_id),
        )
        url, params = await issue(http, target)
        [group] = (await resource_page(svc, OWNER, ctx.tid)).requests
        await decide_resource(
            svc, OWNER, ctx.tid, command(group, "withdraw", group.paths[1])
        )
        res = await http.get(url, params=params)
        assert res.status_code == 200
        assert [p["state"] for p in res.json()["grant"]["paths"]] == [
            "active",
            "withdrawn",
        ]
        assert res.json()["deliveries"] == sorted(
            {o for p in group.paths for o in p.delivery}
        )
        assert not ctx.remote.calls


async def test_expired_reference_and_reversible_empty_schema(db):
    import pytest
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.exc import DBAPIError
    from test_calls_db import migration

    module = migration("20261216_0101_resource_returns.py")

    def apply(sync, operation):
        with Operations.context(MigrationContext.configure(sync)):
            operation()

    sid, task = await populate(db, 1)
    async with AsyncClient(
        transport=ASGITransport(application(db, service)), base_url="http://testserver"
    ) as http:
        [row] = (await search(http, task_id=task))["items"]
        target = dict(
            task_id=task,
            session_id=sid,
            basis="usage",
            target_id=row["record_id"],
            attempt_id=row["attempt_id"],
        )
        url, params = await issue(http, target)
        async with db.begin() as s:
            conn = await s.connection()
            with pytest.raises(DBAPIError, match="Keep active resource"):
                async with conn.begin_nested():
                    await conn.run_sync(apply, module.downgrade)
            await s.execute(
                text("UPDATE workbench_resource_returns SET expires_at=now()")
            )
        res = await http.get(url, params=params)
        assert res.status_code == 404 and "lookup" not in res.text
        async with db.begin() as s:
            conn = await s.connection()
            await conn.run_sync(apply, module.downgrade)
            await conn.run_sync(apply, module.upgrade)
        await issue(http, target)


async def test_shared_skill_does_not_choose_the_latest_commission(db):
    from test_workbench_ledger_db import handover, seed

    from app.application.workbench.ledger import Ledger
    from app.infrastructure.workbench.repository import WorkbenchRepository

    skill = str(uuid4())
    targets = []
    async with AsyncClient(
        transport=ASGITransport(application(db, service)), base_url="http://testserver"
    ) as http:
        for number in [1, 2]:
            _, _, sid = await seed(
                db, kind="expert", root=f"/home/u/research/proj{number}"
            )
            async with db() as s:
                task = (
                    await Ledger(WorkbenchRepository(s)).handover(
                        handover(sid, key=f"k-0000-000{number}"), owner_actor_id=OWNER
                    )
                )["task_id"]
            async with db.begin() as s:
                await WorkbenchRepository(s).append_event(
                    session_id=sid,
                    task_id=task,
                    kind="tool",
                    event_type="capability/skill_read",
                    payload={
                        "skill_id": skill,
                        "version": "5",
                        "digest": "0" * 64,
                        "path": "SKILL.md",
                    },
                )
            [row] = (await search(http, resource="skill", task_id=task))["items"]
            targets.append(
                dict(
                    task_id=task,
                    session_id=sid,
                    basis="usage",
                    target_id=row["record_id"],
                )
            )
        first, last = targets
        url, scope = await issue(http, first)
        _, other = await issue(http, last)
        assert (await http.get(url, params=other)).status_code == 404
        assert (
            await http.post(PATH, json={**last, "target_id": first["target_id"]})
        ).status_code == 404
        viewed = (await http.get(url, params=scope)).json()
        assert (
            viewed["usage"]["record_id"] == first["target_id"]
            and viewed["commission_id"] == first["task_id"]
        )
