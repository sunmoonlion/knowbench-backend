"""Current owner and trial boundaries apply before grouping, pages, detail and hiding."""

import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_calls_db import migration
from test_capabilities_db import service
from test_formal_method_use_routes_db import application
from test_workbench_ledger_db import OTHER, OWNER, handover, seed
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal

from app.application.workbench.ledger import Ledger
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware.auth import get_web_current_user

PATH = "/api/workbench/method-skill-center/usage"


async def populate(db, count=117):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        task = (
            await Ledger(WorkbenchRepository(s)).handover(
                handover(sid), owner_actor_id=OWNER
            )
        )["task_id"]
    async with db.begin() as s:
        await s.execute(
            text("""
            INSERT INTO workbench_calls
            (id,owner_actor_id,session_id,task_id,digest,detail,created_at,updated_at,kind,origin,call_key,status)
            SELECT gen_random_uuid(),:owner,:sid,:task,repeat(md5(i::text),2),jsonb_build_object(
                'tool',jsonb_build_object('name','lookup'), 'purpose','report',
                'approval_token','private-key','arguments',jsonb_build_object('text','private-prompt'),
                'result',jsonb_build_object('value','private-answer'),
                'invocation',jsonb_build_object('turn_id','turn-a')),
                now(),now(),'tool','platform','lookup-'||i,
                CASE WHEN i=1 THEN 'unknown' WHEN i=2 THEN 'not_dispatched' ELSE 'succeeded' END
            FROM generate_series(1,:n) i"""),
            {"owner": OWNER, "task": task, "sid": sid, "n": count},
        )
        repo = WorkbenchRepository(s)
        for event in [
            "capability/resource_read",
            "item/started",
            "item/completed",
            "capability/skill_read",
        ]:
            await repo.append_event(
                session_id=sid,
                kind="tool",
                event_type=event,
                payload={
                    "skill_id": str(uuid4()),
                    "version": "v8",
                    "digest": "0" * 64,
                    "path": "SKILL.md",
                    "content": "private-text",
                },
            )
    return sid, task


async def search(http, **query):
    page = await http.post(PATH + "/search", json=query)
    assert page.status_code == 200, page.text[:400]
    assert "private-" not in page.text
    return page.json()


async def turn_receipts(s, session, task, attempt):
    from datetime import UTC, datetime

    from app.application.workbench.usage_reporting import project
    from app.domain.billing_usage import UsageAck

    repo = WorkbenchRepository(s)
    tokens = dict(input=4, cached_input=0, cache_write=0, output=2, total=6)
    refs = {}
    for thread, turn, amount in (
        ("thread-a", "turn-a", "0.07"),
        ("thread-a", "turn-a", "0.10"),
        ("thread-b", "turn-a", "0.17"),
        ("thread-a", "turn-b", "0.17"),
        ("thread-a", "unmetered", "0.17"),
    ):
        event = await repo.append_event(
            session_id=session,
            task_id=task,
            attempt_id=attempt,
            kind="usage",
            event_type="thread/tokenUsage/updated",
            meter_connection_id=str(uuid4()),
            payload=dict(
                threadId=thread,
                turnId=turn,
                prompt="private-input",
                cost=dict(
                    price=dict(source=str(uuid4()), provider="demo"),
                    currency="CNY",
                    model="m1",
                    call=amount,
                    turn_tokens=tokens,
                    call_tokens=tokens,
                ),
            ),
        )
        rid = event["id"]
        row = (
            (
                await s.execute(
                    text("SELECT * FROM workbench_usage_outbox WHERE ref=:id"),
                    dict(id=rid),
                )
            )
            .mappings()
            .one()
        )
        record = project(dict(**row, issuer="https://issuer.test", subject="owner"))
        ack = UsageAck(
            reference=record.reference,
            evidence=record.evidence,
            recorded=datetime.now(UTC),
            nature="provider_estimate",
            amount=amount,
        )
        await s.execute(
            text(
                "UPDATE workbench_usage_outbox SET ack=cast(:ack AS jsonb),next_check=null WHERE ref=:id"
            ),
            dict(id=rid, ack=ack.model_dump_json()),
        )
        if thread == "thread-a" and turn != "unmetered":
            refs.setdefault(turn, []).append(rid)
    return refs


async def test_usage_correlates_model_receipts_by_exact_turn(db):
    from app.domain.workbench.ai_roles import NO_AI
    from app.domain.workbench.states import AttemptState, TaskState

    sid, task = await populate(db, count=5)
    async with db() as s:
        repo = WorkbenchRepository(s)
        ledger = Ledger(repo)
        await ledger.transition(task, TaskState.VALIDATING)
        await ledger.transition(task, TaskState.QUEUED)
        attempt = (
            await ledger.open_attempt(
                task,
                step_id="review",
                step_version="1",
                human_role="not_required",
                ai_role=NO_AI,
                reserve=Decimal("2"),
            )
        )["attempt_id"]
        for turn, target in (
            ("turn-a", AttemptState.SUSPENDED),
            ("turn-b", AttemptState.COMPLETED),
        ):
            await ledger.attempt_transition(attempt, AttemptState.RUNNING)
            await ledger.attempt_transition(
                attempt, target, consumed=Decimal("0.17"), turn_id=turn
            )
    async with db.begin() as s:
        calls = dict(
            (
                await s.execute(
                    text("""
            UPDATE workbench_calls SET attempt_id=:attempt,
              detail=jsonb_set(jsonb_set(detail,'{invocation,thread_id}','"thread-a"'),'{invocation,turn_id}',to_jsonb(
                CASE call_key WHEN 'lookup-3' THEN 'turn-b' WHEN 'lookup-4' THEN 'unmetered' ELSE 'turn-a' END))
            WHERE task_id=:task RETURNING call_key,id
        """),
                    dict(task=task, attempt=attempt),
                )
            ).all()
        )
        charges = {
            row["model_turn_id"]: str(row["id"])
            for row in await WorkbenchRepository(s).ledger_list(task)
            if row["entry"] == "consume"
        }
        assert set(charges) == {"turn-a", "turn-b"}
        refs = await turn_receipts(s, sid, task, attempt)
    app = application(db, service)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:
        items = {r["record_id"]: r for r in (await search(http, task_id=task))["items"]}
        seen = {}
        for key in ("lookup-3", "lookup-4", "lookup-5", "lookup-1"):
            rid = str(calls[key])
            result = await http.get(f"{PATH}/{rid}")
            assert result.status_code == 200
            row = result.json()
            assert row["amount"] is None and items[rid]["amount"] is None
            expected = [] if key == "lookup-4" else [charges[row["turn_id"]]]
            assert row["cost_receipts"] == expected
            assert row["billing_pending"] is (not expected)
            assert sorted(r["reference"] for r in row["billing_receipts"]) == sorted(
                refs.get(row["turn_id"], [])
            )
            assert "private-" not in result.text
            assert (
                row["fee"]
                == items[rid]["fee"]
                == ("task" if expected else "unconfirmed")
            )
            seen[key] = row["cost_receipts"]
        assert seen["lookup-1"] == seen["lookup-5"] != seen["lookup-3"]

    # A second meter for the same turn must not hide a missing or invalid receipt.
    from app.application.workbench.resource_history import detail

    async with db.begin() as s:
        repo = WorkbenchRepository(s)
        first, second = refs["turn-a"]
        for fault in (
            "DELETE FROM workbench_usage_outbox",
            "UPDATE workbench_usage_outbox SET ack=NULL,next_check=now()",
            "UPDATE workbench_usage_outbox SET ack=jsonb_set(ack,'{amount}','\"0.10\"')",
            "UPDATE workbench_usage_outbox SET ack=jsonb_set(ack,'{nature}','\"runtime_estimate\"')",
            "UPDATE workbench_usage_outbox SET fact=fact-'attempt'",
        ):
            async with s.begin_nested() as point:
                await s.execute(text(fault + " WHERE ref=:ref"), dict(ref=first))
                partial = await detail(repo, OWNER, calls["lookup-1"])
                assert partial.billing_pending
                assert [str(r.reference) for r in partial.billing_receipts] == [second]
                await point.rollback()
        await s.execute(
            text("""UPDATE workbench_usage_outbox SET ack=ack ||
            '{"amount": null,"nature":"unverified"}'::jsonb WHERE ref=:ref"""),
            dict(ref=first),
        )
        unknown = await detail(repo, OWNER, calls["lookup-1"])
        assert unknown.billing_pending
        assert {str(r.reference) for r in unknown.billing_receipts} == {first, second}


def apply(sync, operation):
    with Operations.context(MigrationContext.configure(sync)):
        operation()


async def test_turn_migration_only_binds_unambiguous_receipts(db):
    from test_method_tools_db import context

    module = migration("20261221_0159_model_budget_turn.py")
    task, _, _, _, attempt = await context(db)

    async with db.begin() as s:
        conn = await s.connection()
        await conn.run_sync(apply, module.downgrade)
        await s.execute(
            text("""
            UPDATE workbench_attempts SET refs=refs||'{"runtime_turn_id":"one"}'::jsonb,
              turn_ids='["one"]'::jsonb WHERE id=:id
        """),
            dict(id=attempt),
        )
        debit = text("""
            INSERT INTO workbench_budget_ledger(task_id,attempt_id,entry,amount)
            VALUES (:task,:attempt,'consume',0.17) RETURNING id
        """)
        params = dict(task=task, attempt=attempt)
        original = await s.scalar(debit, params)
        check = text("SELECT model_turn_id FROM workbench_budget_ledger WHERE id=:id")
        for ambiguity in ("two debits", "two turns", "unrelated turn"):
            async with conn.begin_nested() as rollback:
                if ambiguity == "two debits":
                    await s.scalar(debit, params)
                else:
                    await s.execute(
                        text("""
                        UPDATE workbench_attempts SET turn_ids=CAST(:turns AS jsonb)
                        WHERE id=:id
                    """),
                        dict(
                            id=attempt,
                            turns='["one","two"]'
                            if ambiguity == "two turns"
                            else '["other"]',
                        ),
                    )
                await conn.run_sync(apply, module.upgrade)
                assert (await s.execute(check, dict(id=original))).scalar_one() is None
                await rollback.rollback()
        await conn.run_sync(apply, module.upgrade)
        assert await s.scalar(check, dict(id=original)) == "one"
        with pytest.raises(DBAPIError, match="Keep model turn receipts"):
            async with conn.begin_nested():
                await conn.run_sync(apply, module.downgrade)
        assert await s.scalar(check, dict(id=original)) == "one"


async def test_paginated_calls_group_by_task_only_after_scope_and_filter(db):
    sid, task = await populate(db)
    app = application(db, service)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:
        initial = await search(http, limit=33)
        assert (
            initial["total"]
            == initial["matched"]
            == initial["visible"]
            == initial["groups"]
            == 118
        )
        assert len(initial["items"]) == 33
        async with db.begin() as s:
            await WorkbenchRepository(s).append_event(
                session_id=sid,
                kind="tool",
                event_type="capability/skill_read",
                payload={
                    "skill_id": str(uuid4()),
                    "version": "late",
                    "digest": "a" * 64,
                },
            )
        rows = []
        page = initial
        while True:
            assert page["as_of"] == initial["as_of"]
            rows.extend(page["items"])
            if not page["cursor"]:
                break
            page = await search(http, limit=33, cursor=page["cursor"])
        assert len(rows) == len({r["record_id"] for r in rows}) == 118
        assert rows == sorted(
            rows, key=lambda r: (r["at"], r["record_id"]), reverse=True
        )
        first = await search(http, group="task", limit=1)
        assert first["groups"] == 3 and first["total"] == 119
        grouped = await search(
            http, group="task", resource="mcp", mode="codex", purpose="report"
        )
        assert grouped["groups"] == 1 and grouped["items"][0]["group_size"] == 117
        assert grouped["items"][0]["task_id"] == task
        assert (await search(http, resource="skill", version="v8"))["items"][0][
            "status"
        ] == "read"
        assert (await search(http, status="blocked"))["matched"] == 1
        [uncertain] = (await search(http, status="unknown", task_id=task))["items"]
        one = uncertain["record_id"]
        assert (await search(http, term=one))["items"] == [uncertain]
        detail = await http.get(PATH + "/" + one)
        assert detail.status_code == 200 and "private-" not in detail.text
        assert detail.json()["turn_id"] == "turn-a" and detail.json()["amount"] is None
        assert (
            await http.post(
                PATH + "/search", json={"cursor": initial["cursor"], "term": "lookup"}
            )
        ).status_code == 409
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await search(http))["total"] == 0
        assert (
            await http.post(
                PATH + "/search", json={"cursor": initial["cursor"], "limit": 33}
            )
        ).status_code == 409
        assert (await http.get(PATH + "/" + one)).status_code == 404
        app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
        async with db.begin() as s:
            await s.execute(
                text("update workbench_sessions set origin='knowlab-test' where id=:s"),
                {"s": sid},
            )
        narrowed = await search(http, cursor=initial["cursor"], limit=33)
        assert narrowed["total"] == 0 and narrowed["items"] == []
        assert (await http.get(PATH + "/" + one)).status_code == 404


async def test_personal_display_idempotence_and_revoked_access(db):
    sid, task = await populate(db, 3)
    app = application(db, service)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:
        items = (await search(http, task_id=task))["items"]
        record = items[0]["record_id"]
        url = f"{PATH}/{record}/visibility"
        hidden = dict(operation_id=str(uuid4()), revision=0, hidden=True)

        async def choose(body):
            return await http.post(url, json=body)

        first, repeat = await asyncio.gather(choose(hidden), choose(hidden))
        assert (
            first.status_code == repeat.status_code == 200
            and first.json() == repeat.json()
        )
        assert first.json()["revision"] == 1
        assert (
            await choose({**hidden, "operation_id": str(uuid4())})
        ).status_code == 409
        assert (await choose({**hidden, "hidden": False})).status_code == 409
        assert (
            await http.post(
                PATH + "/" + items[1]["record_id"] + "/visibility", json=hidden
            )
        ).status_code == 409
        shown = await search(http, task_id=task)
        assert shown["visible"] == 2 and shown["matched"] == 3 and shown["total"] == 4
        assert (await search(http, visibility="hidden"))["items"][0][
            "record_id"
        ] == record
        restore = dict(operation_id=str(uuid4()), revision=1, hidden=False)
        assert (await choose(restore)).json()["revision"] == 2
        assert (await choose(hidden)).json() == first.json()
        assert (await search(http, visibility="hidden"))["visible"] == 0
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await choose(hidden)).status_code == 404
        app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
        async with db.begin() as s:
            assert (
                await s.scalar(text("SELECT count(*) FROM workbench_usage_preferences"))
            ) == 2
            assert (await s.scalar(text("SELECT count(*) FROM workbench_calls"))) == 3
            await s.execute(
                text(
                    "update workbench_projects set purpose='knowlab-test' where id=(select project_id from workbench_sessions where id=:s)"
                ),
                {"s": sid},
            )
        assert (await choose(restore)).status_code == 404
        assert (await search(http, visibility="all"))["total"] == 0


async def test_preference_schema_does_not_drop_the_original_choice(db):
    module = migration("20261216_0100_usage_preferences.py")
    async with db.begin() as s:
        conn = await s.connection()
        await conn.run_sync(apply, module.downgrade)
        await conn.run_sync(apply, module.upgrade)
        await s.execute(
            text(
                "insert into workbench_usage_preferences values (:actor, gen_random_uuid(),1,gen_random_uuid(),true,now())"
            ),
            {"actor": OWNER},
        )
        with pytest.raises(DBAPIError, match="Keep usage preference receipts"):
            async with conn.begin_nested():
                await conn.run_sync(apply, module.downgrade)
        assert (
            await s.scalar(text("select count(*) from workbench_usage_preferences"))
            == 1
        )


async def test_same_account_read_evidence_survives_withdrawal_without_new_access(db):
    import test_connector_approval_scopes_db as scopes
    from test_capabilities_db import approval

    from app.application.workbench.read_approvals import read_approval, withdraw_read
    from app.application.workbench.resource_history import detail, history
    from app.domain.workbench.read_approvals import ReadWithdrawal
    from app.domain.workbench.resource_history import UsageFilters

    remote = scopes.Records()
    sid, _, key, token = await scopes.setup(db, remote, scopes.READ)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote, operations=(scopes.READ_POLICY,))
        a, b = [
            await scopes.prompt(
                svc, sid, token, key, {"id": "report", "view": "summary"}, n
            )
            for n in ("a", "b")
        ]
        for call in (a, b):
            await svc.actions.decide(
                OWNER,
                call["id"],
                approval(call).model_copy(update={"remember_read": True}),
            )
        before = await read_approval(repo, OWNER, a["id"])
        query = UsageFilters.model_validate(
            {"approval_id": a["id"], "asset_id": a["source_asset_id"]}
        )
        [original] = (await history(repo, OWNER, query)).items
        assert str(original.record_id) == a["id"] and original.status == "succeeded"
        assert (await detail(repo, OWNER, a["id"])).current == "recorded"
        await withdraw_read(
            svc,
            OWNER,
            a["id"],
            ReadWithdrawal(operation_id=uuid4(), revision=before.revision),
        )
        assert (await detail(repo, OWNER, a["id"])).current == "withdrawn"
        assert (await detail(repo, OWNER, b["id"])).current == "recorded"
        assert (await history(repo, OWNER, query)).items == [original]
        assert len(remote.calls) == 2
