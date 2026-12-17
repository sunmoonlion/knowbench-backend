"""Ordinary selection is owner-, path- and content-specific through the real HTTP routes."""

import asyncio
from uuid import uuid4

import pytest
from test_capabilities_db import OWNER, approval
from test_formal_script_execution_db import mixed_expert
from test_ordinary_expert_execution_db import selected_match
from test_workbench_ledger_db import db as db
from test_workbench_task_runtime_db import drive

from app.infrastructure.workbench.repository import WorkbenchRepository


async def prepare_review(client, path, selected):
    prep = (await client.get(path + "/preparation")).json()
    bindings = {
        "expected_revision": 0,
        "model_choices": {},
        "budget_limit": "2",
        "review_digest": selected["review_digest"],
        "values": {"to": "test@example.test"},
        "materials": {},
        "accounts": {k: v[0]["pin"] for k, v in prep["account_options"].items() if v},
    }
    assert (await client.put(path + "/preparation", json=bindings)).status_code == 200
    return (await client.get(path + "/execution-preview?revision=1")).json()


@pytest.mark.parametrize("revoke", [False, True])
async def test_early_then_dispatch(db, monkeypatch, revoke):
    _, expert, leaves, factory, _ = await mixed_expert(db, "success", early=True)
    refs = {expert.reference, *(v.reference for v in leaves)}
    async with selected_match(db, monkeypatch, expert, refs, OWNER, factory) as match:
        client, path, selected, runner, _, _ = match
        view = await prepare_review(client, path, selected)
        actions = [v["business_approval"] for v in view["steps"]]
        assert [a["reason"] for a in actions] == [
            "eligible",
            "unresolved",
            "platform",
        ], actions
        body = {
            "revision": 1,
            "resources": [{"scope_id": s["resource_id"]} for s in view["steps"]],
            "preview_digest": view["preview_digest"],
        }
        target = actions[0]["action_id"]
        for foreign in [
            "sha256:" + "f" * 64,
            actions[1]["action_id"],
            actions[2]["action_id"],
        ]:
            assert (
                await client.put(
                    path + "/execution",
                    json={**body, "approved_actions": [target, foreign]},
                )
            ).status_code == 409
        assert (
            await client.put(
                path + "/execution", json={**body, "approved_actions": [target, target]}
            )
        ).status_code == 422
        chosen = {**body, "approved_actions": [target]}
        confirmed = await client.put(path + "/execution", json=chosen)
        assert confirmed.status_code == 200, confirmed.text
        assert (
            confirmed.json()
            == (await client.put(path + "/execution", json=chosen)).json()
        )
        assert (await client.put(path + "/execution", json=body)).status_code == 409
        task = confirmed.json()["task_id"]
        assert confirmed.json()["approved_actions"] == [target]
        base = f"/api/workbench/tasks/{task}/business-approvals"
        line = (await client.get(base)).json()["items"]
        assert [a["status"] for a in line] == ["approved", "deferred", "deferred"]
        chosen_id = line[0]["decision_id"]
        assert chosen_id and not line[1]["decision_id"]
        url = base + "/withdrawal-preview"
        confirm = base + "/withdrawal"
        invalid = await client.post(
            url, json={"scope": "selected", "decision_ids": ["f" * 64]}
        )
        assert invalid.status_code == 409
        scope = {"scope": "selected", "decision_ids": [chosen_id]}
        one = (await client.post(url, json=scope)).json()
        rest = (await client.post(url, json={"scope": "remaining"})).json()
        assert rest["items"] == one["items"] == line[:1]
        assert (await client.get(base)).json()["items"] == line
        record = one["confirmation"]
        assert (
            await client.put(confirm, json={**record, "decision_ids": []})
        ).status_code == 409

        if revoke:
            both = await asyncio.gather(
                *(client.put(confirm, json=record) for _ in range(2))
            )
            assert both[0].status_code == both[1].status_code == 200
            assert both[0].json() == both[1].json()
            assert both[0].json()["revoked_count"] == 1
            assert (await client.get(base)).json()["items"][0]["status"] == "revoked"
            async with db() as s:
                repo = WorkbenchRepository(s)
                assert not await repo.list_attempts(task)
                assert not any(
                    c["kind"] == "tool" for c in await repo.list_task_calls(OWNER, task)
                )
                assert (
                    len(
                        await repo.list_task_events(
                            task, types=("task/business_approvals_revoked",)
                        )
                    )
                    == 1
                )
            retry = (await client.put(confirm, json=rest["confirmation"])).json()
            assert (
                retry["revoked_count"] == 0
                and retry["results"][0]["status"] == "revoked"
            )
            await drive(runner)
            async with db() as s:
                repo = WorkbenchRepository(s)
                calls = await repo.list_task_calls(OWNER, task)
                (first,) = [c for c in calls if c["kind"] == "tool"]
                assert first["status"] == "awaiting_approval"
                opened = await repo.get_interaction(str(first["interaction_id"]))
                assert opened["prompt"]["subject"]["approval_reason"] == "revoked"
            accepted = await client.post(
                f"/api/workbench/capability-calls/{first['id']}/decision",
                json=approval(first).model_dump(mode="json"),
            )
            assert accepted.status_code == 200, accepted.text
            assert (await client.put(confirm, json=record)).json() == both[0].json()
            await drive(runner)
        else:
            # Hold the adapter between the durable claim and its outbound check.
            from app.application.workbench.capabilities import Capabilities

            original_dispatch = Capabilities._dispatch_call
            committed = asyncio.Event()
            release = asyncio.Event()

            async def hold(svc, owner, call, *args, **kwargs):
                if str(call["task_id"]) == task:
                    committed.set()
                    await asyncio.wait_for(release.wait(), 15)
                return await original_dispatch(svc, owner, call, *args, **kwargs)

            with monkeypatch.context() as race:
                race.setattr(Capabilities, "_dispatch_call", hold)
                driver = asyncio.create_task(drive(runner))
                try:
                    await asyncio.wait_for(committed.wait(), 15)
                    during = (
                        await client.put(confirm, json=rest["confirmation"])
                    ).json()
                    assert during["revoked_count"] == 0
                    assert during["results"][0]["status"] == "dispatching"
                finally:
                    release.set()
                    await driver
            assert (
                await client.put(confirm, json=rest["confirmation"])
            ).json() == during
        async with db() as s:
            repo = WorkbenchRepository(s)
            calls = await repo.list_task_calls(OWNER, task)
            tools = [c for c in calls if c["kind"] == "tool"]
            assert tools, [(c["kind"], c["status"]) for c in calls]
            first = tools[0]
            assert first["status"] == "succeeded", (
                first["status"],
                first["detail"].get("result"),
            )
            assert bool(first["interaction_id"]) == revoke
            assert bool(first["detail"].get("business_approval_ref")) != revoke
            if not revoke:
                assert first["detail"]["business_approval_ref"] == chosen_id
            assert sum(1 for c in tools if c["call_key"] == first["call_key"]) == 1
        original = await client.get(
            f"/api/workbench/sessions/{first['session_id']}/capability-calls?call_id={first['id']}"
        )
        assert original.status_code == 200, original.text
        (public,) = original.json()["calls"]
        assert public["status"] == "succeeded"
        assert "business_approval_ref" not in public["detail"]
        if revoke:
            assert public["business_decision"]["reason"] == "revoked"
            assert public["business_decision"]["method_basis"] == {
                "path": ["lookup"],
                "revision": 1,
                "version": 1,
                "method_scope": "envelope",
                "approved": True,
                "decline_impact": "end_execution",
            }
        else:
            assert public["detail"]["approval_token"] == ""
            assert public.get("business_decision") is None
        if not revoke:
            late = (await client.put(confirm, json=record)).json()
            assert (
                late["revoked_count"] == 0
                and late["results"][0]["status"] == "succeeded"
            )
            assert (await client.put(confirm, json=record)).json() == late
        closed = (await client.post(url, json={"scope": "remaining"})).json()
        assert closed["items"] == []
        empty = (await client.put(confirm, json=closed["confirmation"])).json()
        assert empty["revoked_count"] == 0 and not empty["results"]
        assert (await client.get(base)).json()["items"][0]["withdrawn"] == revoke


def test_only_original_unissued_decisions_are_withdrawn():
    from app.application.workbench.business_revocation import reconcile

    keys = [uuid4().hex for _ in range(8)]
    current = [
        {"decision_id": key, "status": state}
        for key, state in zip(
            [*keys[:7], uuid4().hex],
            ["dispatching", "unknown", *(["approved"] * 6)],
            strict=True,
        )
    ]
    receipt = reconcile(keys, current)
    assert [item["decision_id"] for item in receipt if item["revoked"]] == keys[2:7]
    assert [item["status"] for item in receipt if not item["revoked"]] == [
        "dispatching",
        "unknown",
        "replaced",
    ]


async def test_only_selected_repeated_reads_and_original_bulk_list(db, monkeypatch):
    from types import SimpleNamespace

    from formal_recursive_support import (
        accept_request,
        fresh_request,
        register_completed,
    )
    from test_workbench_routes import principal

    from app.application.workbench.business_actions import matching_action
    from app.domain.workbench.formal_execution import host_snapshot
    from app.domain.workbench.formal_method_execution_generated import (
        FormalMethodExecutionRequest,
    )
    from app.interfaces.http.middleware.auth import get_web_current_user

    root, _, leaves, factory, conductor = await mixed_expert(db, "success", early=True)
    leaf = leaves[0]
    doc = fresh_request(root)
    definition = doc["draft"]["definition"]
    definition["access_requirements"] = definition["access_requirements"][:1]
    definition["what_requires_approval"] = definition["what_requires_approval"][:1]
    proc = definition["procedure"]
    lookup = proc["steps"][0]
    proc.update(
        steps=[
            {**lookup, "id": f"read{i}", "depends_on": [f"read{i - 1}"] if i else []}
            for i in range(9)
        ],
        max_steps=9,
        max_expansions=10,
    )
    proc["exports"]["receipt"]["step"] = "read8"
    doc["dependencies"] = [leaf.reference.model_dump(mode="json")]
    ctx = SimpleNamespace(
        request=FormalMethodExecutionRequest.model_validate(doc),
        factory=factory,
        conductor=conductor,
        owner=OWNER,
    )
    await accept_request(db, ctx)
    expert = await register_completed(db, ctx)
    async with selected_match(
        db, monkeypatch, expert, {expert.reference, leaf.reference}, OWNER, factory
    ) as match:
        client, path, selected, runner, _, _ = match
        view = await prepare_review(client, path, selected)
        targets = [
            item["business_approval"]["action_id"]
            for item in view["steps"]
            if item["business_approval"]["reason"] == "eligible"
        ]
        assert len(set(targets)) == 9, view.get("issues")
        chosen = [key for index, key in enumerate(targets) if index != 2]
        body = {
            "revision": 1,
            "resources": [{"scope_id": s["resource_id"]} for s in view["steps"]],
            "preview_digest": view["preview_digest"],
            "approved_actions": chosen,
        }
        answer = await client.put(path + "/execution", json=body)
        assert answer.status_code == 200, answer.text
        task = answer.json()["task_id"]
        assert (
            await client.put(
                path + "/execution", json={**body, "approved_actions": chosen[::-1]}
            )
        ).json() == answer.json()
        base = f"/api/workbench/tasks/{task}/business-approvals"
        impact = (
            await client.post(base + "/withdrawal-preview", json={"scope": "remaining"})
        ).json()
        assert len(impact["items"]) == 8
        cross_task = f"/api/workbench/tasks/{path.split('/')[-1]}/business-approvals"
        assert (
            await client.put(cross_task + "/withdrawal", json=impact["confirmation"])
        ).status_code == 404
        with monkeypatch.context() as other:
            other.setitem(
                client._transport.app.dependency_overrides,
                get_web_current_user,
                lambda: principal(str(uuid4())),
            )
            assert (await client.get(base)).status_code == 404
            assert (
                await client.put(base + "/withdrawal", json=impact["confirmation"])
            ).status_code == 404

        for _ in range(5):
            await drive(runner)
            rows = (await client.get(base)).json()["items"]
            if rows[2]["status"] == "awaiting_approval":
                break
        assert [row["status"] for row in rows] == [
            "succeeded",
            "succeeded",
            "awaiting_approval",
            *(["approved"] * 6),
        ]
        async with db() as session:
            repo = WorkbenchRepository(session)
            info = await repo.get_task(task, owner_actor_id=OWNER)
            plan = host_snapshot(info)
            call = await repo.capability_call(OWNER, rows[0]["call_id"])
            detail = call["detail"]
            host = SimpleNamespace(
                task=info,
                artifact_read=None,
                intent=detail,
                operation=detail["operation"],
                access=detail["access"],
            )
            assert matching_action(plan, host) is not None
            for patch in [
                {"revision": detail["revision"] + 1},
                {"connection_id": str(uuid4())},
                {"arguments": {"to": "other@example.test"}},
                {"formal_host": {**detail["formal_host"], "slot": "read2"}},
            ]:
                host.intent = {**detail, **patch}
                assert matching_action(plan, host) is None
            host.intent = detail
            host.operation = {**host.operation, "effect": "send"}
            assert matching_action(plan, host) is None
        one = (
            await client.post(
                base + "/withdrawal-preview",
                json={"scope": "selected", "decision_ids": [rows[-1]["decision_id"]]},
            )
        ).json()
        assert (
            await client.put(base + "/withdrawal", json=one["confirmation"])
        ).json()["revoked_count"] == 1
        receipt = (
            await client.put(base + "/withdrawal", json=impact["confirmation"])
        ).json()
        assert receipt["revoked_count"] == 5
        assert [row["status"] for row in receipt["results"]] == [
            "succeeded",
            "succeeded",
            *(["withdrawn"] * 5),
            "revoked",
        ]
        assert (
            await client.put(base + "/withdrawal", json=impact["confirmation"])
        ).json() == receipt
        assert [r["status"] for r in (await client.get(base)).json()["items"]] == [
            "succeeded",
            "succeeded",
            "awaiting_approval",
            *(["revoked"] * 6),
        ]


async def test_manual_read_then_approved_script_does_not_approve_send(db, monkeypatch):
    import os

    from test_formal_script_execution_db import (
        Executor,
        RecordedExecutor,
        collect_script,
    )

    executor = (
        RecordedExecutor()
        if os.environ.get("SCRIPT_TEST_PROVISIONER_URL")
        else Executor()
    )
    _, expert, leaves, factory, _ = await mixed_expert(
        db, "success", executor=executor, early=True, known_script=True
    )
    executor.calls.clear()
    async with selected_match(
        db,
        monkeypatch,
        expert,
        {expert.reference, *(leaf.reference for leaf in leaves)},
        OWNER,
        factory,
    ) as match:
        client, path, selected, runner, execute, _ = match
        view = await prepare_review(client, path, selected)
        actions = [s["business_approval"] for s in view["steps"]]
        assert [a["reason"] for a in actions] == [
            "per_action",
            "eligible",
            "platform",
        ], view.get("issues")
        body = {
            "revision": 1,
            "resources": [{"scope_id": s["resource_id"]} for s in view["steps"]],
            "preview_digest": view["preview_digest"],
        }
        assert (
            await client.put(
                path + "/execution",
                json={**body, "approved_actions": [actions[0]["action_id"]]},
            )
        ).status_code == 409
        receipt = await client.put(
            path + "/execution",
            json={**body, "approved_actions": [actions[1]["action_id"]]},
        )
        assert receipt.status_code == 200, receipt.text
        task = receipt.json()["task_id"]

        async def tools():
            async with db() as s:
                return [
                    c
                    for c in await WorkbenchRepository(s).list_task_calls(OWNER, task)
                    if c["kind"] == "tool"
                ]

        await drive(runner)
        (first,) = await tools()
        assert first["status"] == "awaiting_approval"
        result = await client.post(
            f"/api/workbench/capability-calls/{first['id']}/decision",
            json=approval(first).model_dump(mode="json"),
        )
        assert result.status_code == 200, result.text
        await drive(runner)
        await collect_script(db, execute)
        await drive(runner)
        first, script, last = await tools()
        assert script["status"] == "succeeded" and script["interaction_id"] is None
        assert last["status"] == "awaiting_approval"
        assert executor.calls == [script["id"]]
        async with db() as s:
            entries = await WorkbenchRepository(s).script_budget_entries(script["id"])
            assert entries["consume"]["amount"] > 0
            assert (
                entries["reserve"]["script_evidence"]
                == script["detail"]["script_quote"]
            )
        assert (
            await client.post(
                f"/api/workbench/capability-calls/{last['id']}/decision",
                json=approval(last, "decline").model_dump(mode="json"),
            )
        ).status_code == 200
        await drive(runner)
        assert [c["status"] for c in await tools()] == [
            "succeeded",
            "succeeded",
            "declined",
        ]
        assert executor.calls == [script["id"]]

        async with db() as s:
            assert (await WorkbenchRepository(s).get_task(task))["state"] == "FAILED"


async def test_expiry_between_preview_and_withdrawal_requires_a_fresh_decision(
    db, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    from app.application.workbench import business_actions, business_revocation

    _, expert, leaves, factory, _ = await mixed_expert(db, "success", early=True)
    refs = {expert.reference, *(leaf.reference for leaf in leaves)}
    async with selected_match(db, monkeypatch, expert, refs, OWNER, factory) as match:
        client, path, selected, runner, _, _ = match
        view = await prepare_review(client, path, selected)
        assert view["business_approval_hours"] == 24
        choice = view["steps"][0]["business_approval"]["action_id"]
        result = await client.put(
            path + "/execution",
            json={
                "revision": 1,
                "resources": [{"scope_id": s["resource_id"]} for s in view["steps"]],
                "preview_digest": view["preview_digest"],
                "approved_actions": [choice],
            },
        )
        task = result.json()["task_id"]
        base = f"/api/workbench/tasks/{task}/business-approvals"
        impact = (
            await client.post(base + "/withdrawal-preview", json={"scope": "remaining"})
        ).json()
        assert len(impact["items"]) == 1

        # Only the business approval expires. The resource permission is still valid.
        def expired(task, plan):
            return datetime.now(UTC) - timedelta(minutes=1)

        for module in (business_revocation, business_actions):
            monkeypatch.setattr(module, "approval_deadline", expired)
        receipt = (
            await client.put(base + "/withdrawal", json=impact["confirmation"])
        ).json()
        assert (
            receipt["revoked_count"] == 0
            and receipt["results"][0]["status"] == "expired"
        )
        await drive(runner)
        async with db() as session:
            repo = WorkbenchRepository(session)
            (call,) = [
                row
                for row in await repo.list_task_calls(OWNER, task)
                if row["kind"] == "tool"
            ]
            assert call["status"] == "awaiting_approval"
            opened = await repo.get_interaction(str(call["interaction_id"]))
            assert opened["prompt"]["subject"]["approval_reason"] == "out_of_scope"


@pytest.mark.parametrize("loss", ["expiry", "withdraw", "both"])
async def test_resource_scope_before_any_attempt(db, monkeypatch, loss):
    withdraw = loss == "withdraw"
    elapsed = 0 if withdraw else 1500 if loss == "both" else 11
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import text

    _, expert, leaves, factory, _ = await mixed_expert(db, "success", early=True)
    refs = {expert.reference, *(v.reference for v in leaves)}
    async with selected_match(db, monkeypatch, expert, refs, OWNER, factory) as match:
        client, path, selected, runner, _, _ = match
        view = await prepare_review(client, path, selected)
        assert view["resource_hours"] == 24
        required = [{"scope_id": s["resource_id"]} for s in view["steps"]]
        assert len({s["scope_id"] for s in required}) == 3
        url = path + "/execution"
        base = {
            "revision": 1,
            "preview_digest": view["preview_digest"],
            "approved_actions": [view["steps"][0]["business_approval"]["action_id"]],
        }
        assert (await client.put(url, json=base)).status_code == 422
        until = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        for status, items in (
            (409, required[:1]),
            (422, required + required[:1]),
            (409, [{"scope_id": "sha256:" + "a" * 64}, *required[1:]]),
            (422, [{**required[0], "minutes": 1, "until": until}, *required[1:]]),
            (409, [{**required[0], "until": "2020-01-01T00:00:00Z"}, *required[1:]]),
            (422, [{**required[0], "until": "2030-01-01T00:00:00"}, *required[1:]]),
        ):
            assert (
                await client.put(url, json={**base, "resources": items})
            ).status_code == status
        items = [
            {**required[0], "minutes": 10},
            {**required[1], "until": until},
            required[2],
        ]
        body = {**base, "resources": items}
        created = await client.put(url, json=body)
        assert created.status_code == 200, created.text
        task = created.json()["task_id"]
        assert (
            await client.put(url, json={**base, "resources": items[::-1]})
        ).json() == created.json()
        assert (
            await client.put(url, json={**base, "resources": required})
        ).status_code == 409
        endpoint = f"/api/workbench/tasks/{task}/resource-permissions"
        read = await client.get(endpoint)
        assert read.status_code == 200, read.text
        groups = sorted(read.json()["requests"], key=lambda g: g["paths"][0]["index"])
        steps = [g["paths"][0] for g in groups]
        assert len(steps) == 3 and all(
            p["actions"] == ["withdraw"] and p["status"] == "active" for p in steps
        ), steps
        dates = [datetime.fromisoformat(p["expires_at"]) for p in steps]
        assert dates[1] == datetime.fromisoformat(until)
        assert dates[2] - dates[0] == timedelta(minutes=1430)
        if withdraw:
            record = {
                "operation_id": str(uuid4()),
                "action": "withdraw",
                "request_id": groups[0]["request_id"],
                "revision": groups[0]["revision"],
                "contexts": [steps[0]["context"]],
            }
            response = await client.post(endpoint + "/decisions", json=record)
            assert response.status_code == 200, response.text
            assert (
                await client.post(endpoint + "/decisions", json=record)
            ).json() == response.json()
        else:
            async with db.begin() as session:
                await session.execute(
                    text(
                        "UPDATE workbench_tasks SET created_at=created_at-:minutes*interval '1 minute' WHERE id=:id"
                    ),
                    {"id": task, "minutes": elapsed},
                )
        await drive(runner)
        recheck = (await client.get(endpoint)).json()
        statuses = {
            g["paths"][0]["context"]: g["paths"][0]["status"]
            for g in recheck["requests"]
        }
        assert [statuses[p["context"]] for p in steps] == [
            "withdrawn" if withdraw else "expired",
            "expired" if loss == "both" else "active",
            "expired" if loss == "both" else "active",
        ]
        async with db() as session:
            repo = WorkbenchRepository(session)
            assert not any(
                c["kind"] != "method" for c in await repo.list_task_calls(OWNER, task)
            )
            assert (await repo.get_task(task))["state"] == "WAITING"
        group = next(g for g in recheck["requests"] if g["paths"][0]["current"])
        assert group["waiting"]
        approved = {
            "operation_id": str(uuid4()),
            "action": "grant",
            "request_id": group["request_id"],
            "revision": group["revision"],
            "contexts": [steps[0]["context"]],
            "expires_at": until,
        }
        changed = await client.post(
            endpoint + "/decisions",
            json={**approved, "choice": {"tools": ["another account"]}},
        )
        assert changed.status_code in (400, 403, 409, 422)
        approved_response = await client.post(endpoint + "/decisions", json=approved)
        assert approved_response.status_code == 200, approved_response.text
        assert approved_response.json()["resumed"]
        assert (
            await client.post(endpoint + "/decisions", json=approved)
        ).json() == approved_response.json()
        await drive(runner)
        async with db() as session:
            repo = WorkbenchRepository(session)
            calls = await repo.list_task_calls(OWNER, task)
            if loss == "both":
                (pending,) = [c for c in calls if c["kind"] != "method"]
                assert pending["status"] == "awaiting_approval"
                assert (await repo.get_interaction(str(pending["interaction_id"])))[
                    "prompt"
                ]["subject"]["approval_reason"] == "out_of_scope"
                return
            assert (
                sum(c["kind"] != "method" and c["status"] == "succeeded" for c in calls)
                == 1
            )
        grants = await client.post(
            "/api/workbench/method-skill-center/grants/search",
            json={"task_id": task, "view": "all"},
        )
        assert grants.status_code == 200, grants.text
        assert grants.json()["unverified"] == 0
        assert grants.json()["matched"] == 4
        history = [
            g
            for g in grants.json()["items"]
            if g["paths"][0]["context"] == steps[0]["context"]
        ]
        assert len(history) == 2
        old = next(g for g in history if g["basis"] == "formal")
        assert old["paths"][0]["state"] == ("withdrawn" if withdraw else "expired")
        assert datetime.fromisoformat(old["expires_at"]) == dates[0] - timedelta(
            minutes=elapsed
        )
        replacement = next(g for g in history if g["basis"] == "decision")
        assert replacement["grant_id"] == approved["operation_id"]
        assert replacement["paths"][0]["state"] == "ended"
