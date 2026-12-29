"""A real accepted plan, separate permission decisions and unchanged business calls."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from test_capabilities_db import OWNER
from test_formal_method_use_routes_db import application
from test_resource_delegation_runtime_db import prepare, setup
from test_workbench_ledger_db import OTHER
from test_workbench_ledger_db import db as db

from app.application.workbench.ledger import Ledger
from app.application.workbench.resource_permissions import (
    decide_resource,
    resource_page,
    resource_receipt,
)
from app.domain.workbench.errors import (
    IdempotencyConflict,
    InteractionRejected,
    NotFound,
    StaleStateVersion,
)
from app.domain.workbench.resource_permissions import ResourceDecision
from app.infrastructure.workbench.repository import WorkbenchRepository


def command(group, action, *paths, **kw):
    return ResourceDecision(
        request_id=group.request_id,
        revision=group.revision,
        action=action,
        operation_id=uuid4(),
        contexts=tuple(p.context for p in paths),
        **kw,
    )


async def test_issued_per_path_then_selectively_revoke(db):
    ctx = await setup(db, include_report=True)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = ctx.service(repo)

        async def page():
            return await resource_page(svc, OWNER, ctx.tid)

        [group] = (await page()).requests
        first, second = group.paths
        assert group.waiting and group.suggested.tools == [ctx.key]
        assert first.current and not second.current
        assert not await repo.resource_decisions(OWNER, ctx.tid)
        assert not await repo.list_task_calls(OWNER, ctx.tid)
        grant = command(
            group, "grant", first, expires_at=datetime.now(UTC) + timedelta(minutes=15)
        )
        with pytest.raises(NotFound):
            await resource_page(svc, OTHER, ctx.tid)
        with pytest.raises(NotFound):
            await decide_resource(svc, OTHER, ctx.tid, grant)
        saved = await decide_resource(svc, OWNER, ctx.tid, grant)
        assert saved.outstanding == [second.context] and set(saved.authorized) == {
            first.context
        }
        assert await decide_resource(svc, OWNER, ctx.tid, grant) == saved
        assert (
            await resource_receipt(svc, OWNER, ctx.tid, str(grant.operation_id))
            == saved
        )
        with pytest.raises(IdempotencyConflict):
            await decide_resource(
                svc,
                OWNER,
                ctx.tid,
                grant.model_copy(update={"contexts": (second.context,)}),
            )
        with pytest.raises(StaleStateVersion):
            await decide_resource(svc, OWNER, ctx.tid, command(group, "grant", second))
        [changed] = (await page()).requests
        assert [p.status for p in changed.paths] == ["active", "required"]
        await decide_resource(svc, OWNER, ctx.tid, command(changed, "grant", second))
        [both] = (await page()).requests
        assert not both.waiting and all(p.status == "active" for p in both.paths)
        await decide_resource(svc, OWNER, ctx.tid, command(both, "withdraw", second))
        [current] = (await page()).requests
        assert [p.status for p in current.paths] == ["active", "withdrawn"]
        assert first.context not in (await page()).history[-1].steps
        assert (
            "method_selections"
            not in (await repo.capability_selection(OWNER, ctx.sid))["detail"]
        )
    await prepare(db, ctx)
    assert not ctx.remote.calls


@pytest.mark.parametrize("paused", [False, True])
async def test_refusal_closes_only_original_wait_and_reconsider_requires_original_id(
    db, paused
):
    ctx = await setup(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = ctx.service(repo)
        assert await svc.turns.hold_method(OWNER, ctx.sid)
        task = await repo.get_task(ctx.tid)
        iid = str(task["active_interaction_id"])
        [opened] = await repo.list_task_events(ctx.tid, types=("interaction/opened",))
        it = await repo.get_interaction(iid)
        assert it["kind"] == "resource_permission" and not it["prompt"]["options"]
        with pytest.raises(InteractionRejected):
            await Ledger(repo).respond_interaction(
                iid,
                token=opened["payload"]["token"],
                response={"decision": "continue"},
                owner_actor_id=OWNER,
            )
        [group] = (await resource_page(svc, OWNER, ctx.tid)).requests
        assert group.request_id == it["prompt"]["subject"]["resource_request_id"]
        from app.application.workbench.expert_desk import ExpertDesk

        desk = ExpertDesk(WorkbenchRepository(s, browser_view=True))
        pending = await desk.waiting_page(owner_actor_id=OWNER)
        assert pending["total"] == 1
        [item] = pending["interactions"]
        assert (
            item["resource_request_id"] == group.request_id
            and item["where"]["about"] == "补授权"
        )
        assert (await desk.waiting_page(owner_actor_id=OTHER))["total"] == 0
        assert (await repo.get_interaction(iid))["status"] == "pending"
        refusal = command(group, "refuse", group.paths[0])
        first = await decide_resource(svc, OWNER, ctx.tid, refusal)
        result = await desk.review(iid, owner_actor_id=OWNER)
        assert result["decision"]["resource_operation"] == str(first.operation_id)
        assert result["decision"]["label"] == "已拒绝授权"
        assert (await desk.waiting_page(owner_actor_id=OWNER))["total"] == 0
        assert not first.resumed
        assert (await repo.get_interaction(iid))["status"] == "consumed"
        held = await repo.get_task(ctx.tid)
        assert held["state"] == "WAITING" and not held["active_interaction_id"]
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = ctx.service(repo)
        [prior] = (await resource_page(svc, OWNER, ctx.tid)).requests
        if paused:
            async with repo.transaction():
                await repo.change_task_control(
                    ctx.tid, revision=held["control_revision"], paused=True
                )
            with pytest.raises(StaleStateVersion):
                await decide_resource(
                    svc,
                    OWNER,
                    ctx.tid,
                    command(
                        prior, "reconsider", prior.paths[0], previous=first.operation_id
                    ),
                )
        [group] = (await resource_page(svc, OWNER, ctx.tid)).requests
        assert not group.waiting
        [path] = group.paths
        assert path.status == "refused" and path.actions == ["reconsider"]
        with pytest.raises(StaleStateVersion):
            await decide_resource(
                svc,
                OWNER,
                ctx.tid,
                command(group, "reconsider", path, previous=uuid4()),
            )
        decide = command(group, "reconsider", path, previous=first.operation_id)
        saved = await decide_resource(svc, OWNER, ctx.tid, decide)
        assert (
            saved.previous == first.operation_id
            and saved.operation_id != saved.previous
        )
        assert saved.resumed is not paused
        assert await decide_resource(svc, OWNER, ctx.tid, decide) == saved
        current = await repo.get_task(ctx.tid)
        assert current["state"] == "QUEUED" and bool(current["paused_at"]) == paused
        assert current["budget"] == task["budget"]
        assert (await repo.get_interaction(iid))["response"]["action"] == "refuse"
        assert len(await repo.resource_decisions(OWNER, ctx.tid)) == 2
        assert not ctx.remote.calls


async def test_web_decision_is_owned_by_task_not_conversation(db):
    ctx = await setup(db)
    async with AsyncClient(
        transport=ASGITransport(application(db, ctx.service)),
        base_url="http://testserver",
    ) as client:
        old = f"/api/workbench/sessions/{ctx.sid}/capabilities"
        url = f"/api/workbench/tasks/{ctx.tid}/resource-permissions"
        assert (
            await client.put(
                old,
                json={"revision": 0, "tools": [ctx.key], "method_context": "a" * 64},
            )
        ).status_code == 422
        assert (await client.post(old + "/revoke-method", json={})).status_code == 404
        resp = await client.get(url)
        assert resp.status_code == 200, resp.text
        [group] = resp.json()["requests"]
        operation = str(uuid4())
        sent = {
            "operation_id": operation,
            "request_id": group["request_id"],
            "revision": group["revision"],
            "contexts": [group["paths"][0]["context"]],
            "action": "grant",
        }
        reply = await client.post(url + "/decisions", json=sent)
        assert reply.status_code == 200, reply.text
        assert (
            await client.get(url + "/decisions/" + operation)
        ).json() == reply.json()
        assert not ctx.remote.calls


async def test_resource_migration_preserves_live_receipts(db):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from test_calls_db import migration

    module = migration("20261216_0097_task_resource_decisions.py")

    def apply(sync, operation):
        with Operations.context(MigrationContext.configure(sync)):
            operation()

    ctx = await setup(db)
    async with db() as s:
        conn = await s.connection()
        await conn.run_sync(apply, module.downgrade)
        await conn.run_sync(apply, module.upgrade)
        await s.commit()
        repo = WorkbenchRepository(s)
        svc = ctx.service(repo)
        [request] = (await resource_page(svc, OWNER, ctx.tid)).requests
        receipt = await decide_resource(
            svc, OWNER, ctx.tid, command(request, "grant", *request.paths)
        )
        assert list(receipt.deadlines.values()) == [receipt.expires_at]
        await s.commit()
        with pytest.raises(DBAPIError, match="Preserve task resource decisions"):
            await (await s.connection()).run_sync(apply, module.downgrade)
        await s.rollback()
        assert (await resource_page(svc, OWNER, ctx.tid)).history == [receipt]
        assert (
            await s.scalar(
                text("SELECT count(*) FROM workbench_task_resource_decisions")
            )
            == 1
        )


@pytest.mark.parametrize("next_action", ["grant", "refuse", "reach", "cancel"])
async def test_partial_decision_keeps_one_request_without_blocking_other_steps(
    db, next_action
):
    from app.application.workbench.expert_desk import ExpertDesk
    from app.domain.workbench.states import TaskState

    ctx = await setup(db, include_report=True)
    async with db() as s:
        repo = WorkbenchRepository(s, browser_view=True)
        svc = ctx.service(repo)
        assert await svc.turns.hold_method(OWNER, ctx.sid)
        desk = ExpertDesk(repo)

        async def one():
            pending = await desk.waiting_page(owner_actor_id=OWNER)
            assert pending["total"] == 1
            return pending["interactions"][0]

        opened = await one()
        iid = opened["interaction_id"]
        [group] = (await resource_page(svc, OWNER, ctx.tid)).requests
        first, second = group.paths
        assert opened["resource_request_id"] == group.request_id
        receipt = await decide_resource(
            svc, OWNER, ctx.tid, command(group, "grant", first)
        )
        assert receipt.resumed and receipt.outstanding == [second.context]
        task = await repo.get_task(ctx.tid)
        assert task["state"] == "QUEUED" and not task["active_interaction_id"]
        pending = await one()
        assert pending["interaction_id"] == iid
        assert pending["resource_request_id"] == group.request_id
        assert pending["where"]["step"]["index"] == second.index + 1
        assert not await repo.task_waits(ctx.tid)
        assert not (await desk.waiting_page(owner_actor_id=OTHER))["total"]
        if next_action == "cancel":
            await Ledger(repo).transition(ctx.tid, TaskState.CANCELLED)
            assert not (await desk.waiting_page(owner_actor_id=OWNER))["total"]
            assert (await repo.get_interaction(iid))["status"] == "cancelled"
            return
        if next_action == "reach":
            from app.domain.workbench.states import AttemptState

            led = Ledger(repo)
            opened = await led.open_method_step(
                ctx.tid, expected_version=task["state_version"]
            )
            step = opened["attempt_id"]
            await led.attempt_transition(step, AttemptState.RUNNING)
            async with repo.transaction():
                result = await repo.put_artifact(
                    task_id=ctx.tid,
                    attempt_id=step,
                    name=first.delivery[0],
                    kind="step",
                    content={"rows": ["synthetic"]},
                )
                await led.attempt_transition(
                    step,
                    AttemptState.COMPLETED,
                    output_artifacts=[
                        {k: result[k] for k in ("id", "name", "version")}
                    ],
                )
                latest = await repo.get_task(ctx.tid)
                await repo.cas_task(
                    ctx.tid,
                    expected_version=latest["state_version"],
                    current_step=second.index,
                )
            assert await svc.turns.hold_method(OWNER, ctx.sid)
            assert (await one())["interaction_id"] == iid
            task = await repo.get_task(ctx.tid)
            assert (
                str(task["active_interaction_id"]) == iid and task["state"] == "WAITING"
            )
            assert len(await repo.task_waits(ctx.tid)) == 1
        [now] = (await resource_page(svc, OWNER, ctx.tid)).requests
        changed = await decide_resource(
            svc,
            OWNER,
            ctx.tid,
            command(now, "refuse" if next_action == "refuse" else "grant", second),
        )
        assert changed.resumed == (next_action == "reach")
        assert not (await desk.waiting_page(owner_actor_id=OWNER))["total"]
        assert (await repo.get_interaction(iid))["status"] == "consumed"
        assert (await repo.get_task(ctx.tid))["state"] == "QUEUED"
        assert not ctx.remote.calls
