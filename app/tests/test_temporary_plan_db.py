"""An empty authorized expert directory leads to a recoverable plan using a purchased tool."""

import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from formal_plan_support import setup_plan
from formal_recursive_support import register_completed
from test_capabilities_db import approval
from test_ordinary_expert_execution_db import selected_match
from test_workbench_ledger_db import db as db
from test_workbench_task_runtime_db import drive

from app.domain.workbench.errors import StaleStateVersion
from app.infrastructure.workbench.repository import WorkbenchRepository


def receipt_proposal():
    return {
        "action": "hit",
        "pending_choice": None,
        "operator": "leaf",
        "reason": "Use the qualified receipt tool.",
        "step": {
            "id": "send",
            "method": "m1",
            "task": "Send the receipt",
            "inputs": {"to": {"source": "caller", "name": "to"}},
        },
    }


def confirmed_receipt():
    return {
        "confirmed": True,
        "routing_required": False,
        "cases": {},
        "step_text": {"n1": "Send the receipt"},
    }


async def test_empty_intake_temporary_plan_runs_only_after_confirmation(
    db, monkeypatch
):
    ctx = await setup_plan(db)
    await register_completed(db, ctx)
    ctx.remote.calls.clear()
    desk = AsyncMock()
    desk.submit.return_value = {
        "request_id": str(uuid4()),
        "handoff": "new",
        "studio_method_id": str(uuid4()),
    }
    qualified = {ctx.leaf.reference}
    choice = receipt_proposal()
    async with selected_match(
        db,
        monkeypatch,
        ctx.leaf,
        qualified,
        ctx.owner,
        ctx.factory,
        planning_choice=choice,
        incubations=desk,
        question="Please return a receipt，不要无限重试",
    ) as match:
        client, path, selection, runner, factory, model = match
        review = {"review_digest": selection["review_digest"]}
        assert not model.turn_inputs and not ctx.remote.calls
        p = path + "/temporary-plan"
        a, b = await asyncio.gather(*(client.put(p, json=review) for _ in range(2)))
        assert a.status_code == b.status_code == 200 and a.json() == b.json(), a.text
        await drive(runner)
        response = await client.get(p)
        assert response.status_code == 200, response.text
        sketch = response.json()
        assert sketch["outcome"] == "plan" and len(sketch["scope"]["steps"]) == 1, (
            sketch
        )
        assert "不要无限重试" in str(model.turn_inputs[0])
        assert sketch["required_capabilities"] == []
        assert len(model.turn_inputs) == 1 and not ctx.remote.calls
        decision = {**review, "sketch_digest": sketch["sketch_digest"]}
        assert (await client.put(p + "/adoption", json=decision)).status_code == 409
        invalid = {**confirmed_receipt(), "cases": {"send": ["A"]}}
        assert (
            await client.put(p + "/adoption", json={**decision, "review": invalid})
        ).status_code == 409
        assert not ctx.remote.calls
        decision["review"] = confirmed_receipt()
        for _ in range(2):
            response = await client.put(p + "/adoption", json=decision)
            assert response.status_code == 200, response.text
        assert (
            await client.put(
                p + "/saved", json={"review_digest": sketch["sketch_digest"]}
            )
        ).status_code == 200
        prep = (await client.get(path + "/preparation")).json()
        bindings = {
            **review,
            "expected_revision": 0,
            "model_choices": {},
            "budget_limit": "1",
            "values": {"to": "test@example.test"},
            "accounts": {k: v[0]["pin"] for k, v in prep["account_options"].items()},
            "materials": {},
        }
        response = await client.put(path + "/preparation", json=bindings)
        assert response.status_code == 200, response.text
        view = (await client.get(path + "/execution-preview?revision=1")).json()
        assert not view["issues"] and not view["dispatch_gap"], view
        assert not ctx.remote.calls
        ack = await client.put(
            path + "/execution",
            json={
                "revision": 1,
                "resources": [{"scope_id": s["resource_id"]} for s in view["steps"]],
                "preview_digest": view["preview_digest"],
            },
        )
        assert ack.status_code == 200, ack.text
        tid = ack.json()["task_id"]
        await drive(runner)
        async with db() as s:
            repo = WorkbenchRepository(s)
            attempts = await repo.list_attempts(tid)
            # A new planning Task continues the work. The final deterministic
            # call retains the link, without creating another AI attempt.
            planning_id = a.json()["planning_task"]

            async def load_dispatch(task_id, event):
                fact = await repo.latest_task_payload(task_id, event)
                assert fact is not None
                return fact["agent_dispatch"]

            planning = await load_dispatch(planning_id, "task/received")
            origin = await load_dispatch(planning["work_id"], "agent/assigned")
            execution = await load_dispatch(tid, "task/received")
            intake = await load_dispatch(planning["work_id"], "task/received")
            assert intake["work_id"] == planning["work_id"]
            assert "ai_role" not in intake and "participant_id" not in intake
            assert "ai_role" not in planning and "ai_role" not in execution
            current = await repo.get_task(tid)
            url = f"/api/workbench/projects/{current['project_id']}/sessions/{current['session_id']}/commissions"
            page = await client.get(url)
            assert page.status_code == 200
            dto = page.json()
            assert [row["id"] for row in dto["commissions"]] == [planning["work_id"]]
            assert [row["task_id"] for row in dto["selected"]["history"]] == [
                planning["work_id"],
                planning_id,
                tid,
            ]
            for source in (planning["work_id"], planning_id, tid):
                route = await client.get(f"/api/workbench/tasks/{source}/location")
                assert route.status_code == 200
                assert route.json() == {
                    "actor_id": str(current["owner_actor_id"]),
                    "task_id": source,
                    "project_id": str(current["project_id"]),
                    "session_id": str(current["session_id"]),
                    "kind": "expert",
                    "commission_id": planning["work_id"],
                }
            assert dto["selected"]["task_id"] == tid
            assert dto["selected"]["phase"] == "execution"
            assert dto["selected"]["delivered_at"] is None
            assert dto["selected"]["cost_verified"]
            assert (
                await client.get(url, params={"selected": planning_id})
            ).status_code == 404
            rounds = await repo.list_attempts(planning_id)
            assert rounds
            for attempt in rounds:
                dispatch = attempt["refs"]["agent_dispatch"]
                assert dispatch["participant_id"] == planning["participant_id"]
                assert dispatch["ai_role"] == "planner"
            assert (
                planning["participant_id"]
                == origin["participant_id"]
                == execution["participant_id"]
            )
            assert planning["work_id"] == execution["work_id"]
            assert all(
                "agent_dispatch" not in step["refs"]
                and step["refs"]["ai_role"] == "not_required"
                for step in attempts
            )
            calls = [
                await repo.capability_call(
                    ctx.owner, step["refs"]["capability_call_id"]
                )
                for step in attempts
            ]
        assert len(calls) == 1 and not ctx.remote.calls
        returns = "/api/workbench/method-skill-center/returns"
        target = dict(
            basis="usage",
            target_id=str(calls[0]["id"]),
            task_id=tid,
            attempt_id=str(attempts[0]["id"]),
            session_id=str(current["session_id"]),
        )
        link = await client.post(returns, json=target)
        assert link.status_code == 200, link.text[:178]
        assert link.json()["commission_id"] == planning["work_id"] != tid
        location = returns + "/" + link.json()["reference"]
        scope = {
            k: link.json()[k] for k in ["project_id", "session_id", "commission_id"]
        }
        pending = await client.get(location, params=scope)
        assert (
            pending.status_code == 200
            and pending.json()["usage"]["status"] == "pending"
        )
        assert (
            await client.post(
                returns, json={**target, "attempt_id": str(rounds[0]["id"])}
            )
        ).status_code == 404
        assert not ctx.remote.calls
        res = await client.post(
            f"/api/workbench/capability-calls/{calls[0]['id']}/decision",
            json=approval(calls[0]).model_dump(mode="json"),
        )
        assert res.status_code == 200, res.text
        await drive(runner)
        result = (await client.get(path)).json()
        delivered = (
            await client.get(url, params={"selected": planning["work_id"]})
        ).json()["selected"]
        assert delivered["phase"] == "delivered" and delivered["delivered_at"]
        finished = await client.get(location, params=scope)
        assert finished.status_code == 200, finished.text[:178]
        assert finished.json()["usage"]["authorization_id"]
        assert (
            finished.json()["closed"]
            and finished.json()["usage"]["status"] == "succeeded"
        )
        assert delivered["id"] == dto["selected"]["id"] and delivered["cost_verified"]
        project_url = f"/api/workbench/projects/{current['project_id']}"
        project = (await client.get(project_url)).json()
        board = (await client.get(project_url + "/board")).json()
        overview = (await client.get("/api/workbench/expert/overview")).json()
        for surface in (
            project["commissions"],
            [card for col in board["columns"] for card in col["cards"]],
            overview["returned"],
        ):
            assert [c["id"] for c in surface] == [delivered["id"]]
            assert surface[0]["costs"] == delivered["costs"]
        assert not overview["running"]
        assert result["delivery"] == {"receipt": "test@example.test"}, result
        assert delivered["delivery"]["content"] == result["delivery"]
        assert delivered["delivery"]["version"] == 1
        assert all("delivery" not in c for c in project["commissions"])
        assert len(model.turn_inputs) == 1 and len(ctx.remote.calls) == 1

        audit = (await client.get(p + "/audit")).json()
        assert (
            len(audit["rounds"]) == 1
            and audit["rounds"][0]["catalog"]["trace"][0]["by"] == "host"
        )
        assert audit["execution"][
            "artifact_id"
        ] and "test@example.test" not in json.dumps(audit)
        suggestion = result["feedback"]["suggested_plan"]
        assert suggestion == {
            "sketch_digest": sketch["sketch_digest"],
            "methods": [ctx.leaf.reference.model_dump(mode="json")],
            "outputs": ["receipt"],
        }
        command = {
            **review,
            "gap": "Add source references",
            "plan_digest": sketch["sketch_digest"],
        }
        for _ in range(2):
            handoff = await client.put(path + "/handoff", json=command)
            assert handoff.status_code == 200, handoff.text
        assert (await client.get(path)).json()["feedback"]["handoff"] == handoff.json()
        sent = desk.submit.await_args.args[0]
        assert sent[
            "suggested_plan"
        ] == suggestion and "test@example.test" not in json.dumps(sent)
        desk.submit.assert_awaited_once()
        original = result["task_id"]
        response = await client.post(
            "/api/workbench/projects/" + result["project_id"] + "/find-expert",
            json={
                "retain_empty": True,
                "idempotency_key": "a-second-run",
                "question": "Another receipt",
                "match_budget": {"limit": "2", "currency": "CNY"},
                "match_contract": "knowbench/expert-match/v5",
            },
        )
        second = "/api/workbench/find-expert/" + response.json()["task_id"]
        digest = (await client.get(second)).json()["formal"]["review_digest"]
        again = await client.put(
            second + "/temporary-plan/adoption",
            json={
                "review_digest": digest,
                "sketch_digest": sketch["sketch_digest"],
                "source_task": original,
                "review": confirmed_receipt(),
            },
        )
        assert again.status_code == 200, again.text
        assert not (await client.get(second + "/preparation")).json()["revision"]
        assert len(model.turn_inputs) == 1 and len(ctx.remote.calls) == 1


async def test_clarification_requires_separately_authorized_pinned_probe(
    db, monkeypatch
):
    ctx = await setup_plan(db)
    await register_completed(db, ctx)
    library = AsyncMock()
    pin = {"material_id": str(uuid4()), "version_no": 3, "sha256": "d" * 64}
    header = {"sheet": "", "column": "transaction_id"}
    library.check_planning_column.return_value = {**pin, **header, "status": "unknown"}
    library.preparation_material.return_value = ("ledger", {(3, pin["sha256"])})
    token = AsyncMock(return_value="user-session")
    clarification = {
        "action": "clarify",
        "reason": "Is the transaction identifier present?",
    }
    async with selected_match(
        db,
        monkeypatch,
        ctx.leaf,
        {ctx.leaf.reference},
        ctx.owner,
        ctx.factory,
        planning_choice=clarification,
        token=token,
        library=library,
    ) as match:
        client, path, selection, runner, _, model = match
        p = path + "/temporary-plan"
        review = {"review_digest": selection["review_digest"]}
        r = await client.put(p, json=review)
        assert r.status_code == 200, r.text
        child = r.json()["planning_task"]
        cmd = {**pin, **header, **review, "planning_task": child}
        assert (await client.put(p + "/probe", json=cmd)).status_code == 409
        await drive(runner)
        library.check_planning_column.assert_not_awaited()
        # A failed read commits the permission and allows only an identical retry.
        library.check_planning_column.side_effect = StaleStateVersion(
            "source unavailable"
        )
        assert (await client.put(p + "/probe", json=cmd)).status_code == 409
        assert (
            await client.put(p + "/probe", json={**cmd, "column": "extra"})
        ).status_code == 409
        library.check_planning_column.assert_awaited_once()
        library.check_planning_column.side_effect = None
        library.check_planning_column.reset_mock()
        first, second = await asyncio.gather(
            *(client.put(p + "/probe", json=cmd) for _ in range(2))
        )
        assert first.status_code == 200 and first.json() == second.json(), first.text
        library.check_planning_column.assert_awaited_once()
        assert (
            await client.put(p + "/probe", json={**cmd, "column": "extra"})
        ).status_code == 409
        assert (await client.get(p)).json()["probe"]["result"]["status"] == "unknown"
        resume = {**review, "previous": child, "probe_digest": first.json()["consent"]}
        library.preparation_material.return_value = (None, set())
        assert (await client.put(p, json=resume)).status_code == 409
        library.preparation_material.return_value = ("ledger", {(3, pin["sha256"])})
        model.replies.append(json.dumps(clarification))
        r = await client.put(p, json=resume)
        assert r.status_code == 200, r.text
        await drive(runner)
        assert (await client.get(p)).json()["remaining_rounds"] == 0
        assert len(model.turn_inputs) == 2 and "transaction_id" in str(
            model.turn_inputs[-1]
        )
        assert (
            await client.put(
                p,
                json={
                    **review,
                    "previous": r.json()["planning_task"],
                    "clarification": "retry",
                },
            )
        ).status_code == 409


async def test_unsupported_requirement_stops_before_model_or_catalog(db, monkeypatch):
    ctx = await setup_plan(db)
    await register_completed(db, ctx)
    async with selected_match(
        db,
        monkeypatch,
        ctx.leaf,
        {ctx.leaf.reference},
        ctx.owner,
        ctx.factory,
        planning_choice={"outcome": "gap", "steps": [], "explanation": "missing"},
    ) as match:
        client, path, selection, _, _, model = match
        response = await client.put(
            path + "/temporary-plan",
            json={
                "review_digest": selection["review_digest"],
                "required_capabilities": ["future_operation"],
            },
        )
        assert (
            response.json()["missing"] == ["future_operation"]
            and response.json()["catalog_queries"] == 0
        )
        assert not model.turn_inputs


async def test_model_requests_contract_search_and_runner_change_blocks_adoption(
    db, monkeypatch
):
    from app.application.workbench import temporary_planning
    from app.interfaces.http.web import workbench_expert as routes

    original_catalog = temporary_planning.catalog

    async def partial_window(*args, **kwargs):
        snapshot = await original_catalog(*args, **kwargs)
        return {**snapshot, "partial": True}

    monkeypatch.setattr(temporary_planning, "catalog", partial_window)
    ctx = await setup_plan(db)
    await register_completed(db, ctx)
    pick = {
        "action": "clarify",
        "reason": "Inspect the receipt contract",
        "search_goal": "receipt",
    }
    async with selected_match(
        db,
        monkeypatch,
        ctx.leaf,
        {ctx.leaf.reference},
        ctx.owner,
        ctx.factory,
        planning_choice=pick,
    ) as match:
        client, path, selection, runner, _, model = match
        p = path + "/temporary-plan"
        review = {"review_digest": selection["review_digest"]}
        response = await client.put(p, json={**review, "catalog_mode": "directory"})
        assert response.status_code == 200, response.text
        await drive(runner)
        child = response.json()["planning_task"]
        actual = receipt_proposal()
        model.replies.append(json.dumps(actual))
        result = await client.put(p, json={**review, "previous": child})
        assert result.status_code == 200, result.text
        await drive(runner)
        result = (await client.get(p)).json()
        assert result["outcome"] == "plan" and result["catalog_queries"] == 2, result
        log = (await client.get(p + "/audit")).json()
        assert log["rounds"][1]["catalog"]["trace"][-1]["by"] == "model"
        assert len(model.turn_inputs) == 2
        original = routes.find_expert_service

        def switched(session):
            service = original(session)
            service.script_enabled = not service.script_enabled
            return service

        monkeypatch.setattr(routes, "find_expert_service", switched)
        assert (await client.get(p)).json()["outcome"] == "gap"
        assert (
            await client.put(
                p + "/adoption",
                json={
                    **review,
                    "sketch_digest": result["sketch_digest"],
                    "review": confirmed_receipt(),
                },
            )
        ).status_code == 409


def test_superfluous_steps_without_a_binding_are_rejected():
    import pytest
    from test_formal_expert_intake_db import Registry

    from app.domain.workbench.formal_method_generated import (
        MethodRef,
    )
    from app.domain.workbench.temporary_plan import Choice, root_for

    registry = Registry()
    docs = list(registry.entries.values())
    refs = [MethodRef.model_validate(row["reference"]) for row in docs]
    assert len(refs) >= 2
    # Complete graphs with unrelated inputs and outputs cannot be stacked without a binding.
    versions = {ref: registry.definitions[ref] for ref in refs}
    with pytest.raises(ValueError):
        root_for(
            str(uuid4()),
            "give one output",
            Choice(outcome="plan", steps=refs, explanation="Extra steps"),
            versions,
        )


async def test_ready_proposal_can_be_replanned_and_only_the_current_review_adopted(
    db, monkeypatch
):
    ctx = await setup_plan(db)
    await register_completed(db, ctx)
    ctx.remote.calls.clear()
    async with selected_match(
        db,
        monkeypatch,
        ctx.leaf,
        {ctx.leaf.reference},
        ctx.owner,
        ctx.factory,
        planning_choice=receipt_proposal(),
    ) as match:
        client, path, selection, runner, _, model = match
        p = path + "/temporary-plan"
        evidence = {"review_digest": selection["review_digest"]}
        (await client.put(p, json=evidence)).raise_for_status()
        await drive(runner)
        first = (await client.get(p)).json()
        model.replies.append(json.dumps(receipt_proposal()))
        (
            await client.put(
                p,
                json={
                    **evidence,
                    "previous": first["planning_task"],
                    "clarification": "Explain the named recipient.",
                },
            )
        ).raise_for_status()
        await drive(runner)
        last = (await client.get(p)).json()
        assert "previous_selection" in str(model.turn_inputs[-1])
        assert (
            last["remaining_rounds"] == 0
            and last["sketch_digest"] != first["sketch_digest"]
        )
        edited = {
            **confirmed_receipt(),
            "step_text": {"n1": "Send the named recipient a receipt"},
        }

        async def adopt(data, review):
            return await client.put(
                p + "/adoption",
                json={
                    **evidence,
                    "sketch_digest": data["sketch_digest"],
                    "review": review,
                },
            )

        assert (await adopt(first, edited)).status_code == 409
        assert (
            await adopt(last, {**edited, "routing_required": True})
        ).status_code == 409
        (await adopt(last, edited)).raise_for_status()
        saved = (await client.get(p)).json()
        assert saved["selection"]["steps"][0]["task"] == edited["step_text"]["n1"]
        assert saved["sketch_digest"] != last["sketch_digest"]
        assert not ctx.remote.calls


@pytest.mark.parametrize("second_valid", [True, False])
async def test_immediate_plan_repairs_the_graph_once_under_the_original_task_budget(
    db, monkeypatch, second_valid
):
    ctx = await setup_plan(db)
    await register_completed(db, ctx)
    ctx.remote.calls.clear()
    bad = {**receipt_proposal(), "operator": "branch"}
    async with selected_match(
        db,
        monkeypatch,
        ctx.leaf,
        {ctx.leaf.reference},
        ctx.owner,
        ctx.factory,
        planning_choice=bad,
    ) as match:
        client, path, selection, runner, _, model = match
        p = path + "/temporary-plan"
        model.replies.append(json.dumps(receipt_proposal() if second_valid else bad))
        (
            await client.put(p, json={"review_digest": selection["review_digest"]})
        ).raise_for_status()
        await drive(runner)
        receipt = (await client.get(p)).json()
        assert len(model.turn_inputs) == 2 and not ctx.remote.calls
        assert (
            '"$defs"' in model.turn_inputs[0]
            and '"ProposedStep"' in model.turn_inputs[0]
        )
        assert (
            "Operation and method bindings disagree"
            in model.turn_inputs[1].split("What failed last time")[-1]
        )
        audit = (await client.get(p + "/audit")).json()
        assert len(audit["rounds"]) == 1 and len(audit["rounds"][0]["attempts"]) == 2
        if second_valid:
            assert receipt["outcome"] == "plan" and receipt["sketch_digest"]
        else:
            assert receipt["outcome"] == "gap" and "sketch_digest" not in receipt
            assert receipt["explanation"] == "selection_repair_failed"


@pytest.mark.parametrize("inspect_first", [False, True])
async def test_no_repair_or_inspection_continuation_after_planning_deadline(
    db, monkeypatch, inspect_first
):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import Mock

    from app.application.workbench import task_runtime

    ctx = await setup_plan(db)
    await register_completed(db, ctx)
    ctx.remote.calls.clear()
    bad = {**receipt_proposal(), "operator": "branch"}
    async with selected_match(
        db,
        monkeypatch,
        ctx.leaf,
        {ctx.leaf.reference},
        ctx.owner,
        ctx.factory,
        planning_choice={"action": "inspect", "pending_choice": None, "methods": ["m1"]}
        if inspect_first
        else bad,
    ) as match:
        client, path, selection, runner, _, model = match
        clock = Mock()
        clock.now.return_value = datetime.now(UTC) + timedelta(minutes=3)
        monkeypatch.setattr(task_runtime, "datetime", clock)
        p = path + "/temporary-plan"
        (
            await client.put(p, json={"review_digest": selection["review_digest"]})
        ).raise_for_status()
        await drive(runner)
        receipt = (await client.get(p)).json()
        assert (
            receipt["outcome"] == "gap"
            and receipt["explanation"] == "selection_planning_timeout"
        )
        assert len(model.turn_inputs) == 1 and not ctx.remote.calls


async def test_catalog_inspection_is_settled_and_resumed_before_user_confirmation(
    db, monkeypatch
):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import Mock

    from app.application.workbench import task_runtime

    # A shorter per-turn timeout must not replace the 150-second whole-plan budget.
    clock = Mock()
    clock.now.return_value = datetime.now(UTC) + timedelta(seconds=40)
    monkeypatch.setattr(task_runtime, "datetime", clock)
    monkeypatch.setattr(task_runtime, "STEP_TIMEOUT_SECONDS", 20.0)
    ctx = await setup_plan(db)
    await register_completed(db, ctx)
    ctx.remote.calls.clear()
    async with selected_match(
        db,
        monkeypatch,
        ctx.leaf,
        {ctx.leaf.reference},
        ctx.owner,
        ctx.factory,
        planning_choice={
            "action": "inspect",
            "methods": ["m1"],
            "pending_choice": None,
        },
    ) as match:
        client, path, selection, runner, _, model = match
        model.replies.append(json.dumps(receipt_proposal()))
        p = path + "/temporary-plan"
        started = await client.put(
            p, json={"review_digest": selection["review_digest"]}
        )
        assert started.status_code == 200
        await drive(runner)
        current = (await client.get(p)).json()
        assert (
            current["outcome"] == "plan"
            and len(model.turn_inputs) == 2
            and not ctx.remote.calls
        )
        async with db() as session:
            repo = WorkbenchRepository(session)
            tid = current["planning_task"]
            saved = await repo.latest_task_payload(tid, "planning/node_assessed")
            assert saved is not None
            assert saved["shown"] == ["m1"] and saved["turns"] == 1
            attempts = await repo.list_attempts(tid)
            assert len(attempts) == 2 and all(
                a["status"] == "COMPLETED" for a in attempts
            )


@pytest.mark.parametrize("from_directory", [False, True])
async def test_focused_replan_carries_old_tree_across_revocation_and_only_offers_current_methods(
    db, monkeypatch, from_directory
):
    ctx = await setup_plan(db)
    expert = await register_completed(db, ctx)
    qualified = {ctx.leaf.reference}
    async with selected_match(
        db,
        monkeypatch,
        ctx.leaf,
        qualified,
        ctx.owner,
        ctx.factory,
        planning_choice=receipt_proposal(),
    ) as match:
        client, path, selection, runner, _, model = match
        qualified.add(expert.reference)
        path += "/temporary-plan"
        review = {"review_digest": selection["review_digest"]}
        for index, ref in enumerate((expert.reference, ctx.leaf.reference)):
            response = await client.put(path, json=review)
            response.raise_for_status()
            tid = response.json()["planning_task"]
            async with db() as session:
                task = await WorkbenchRepository(session).get_task(tid)
            question = task["original_input"]["input"]
            entries = question["catalog"]["entries"]
            alias = next(
                e["alias"]
                for e in entries
                if e["reference"] == ref.model_dump(mode="json")
            )
            pick = receipt_proposal()
            pick["step"]["method"] = alias
            if index:
                assert len(entries) == 1
                assert question["previous_selection"]["tree"]["nodes"][0]["id"] == "n1"
            model.replies[:] = [json.dumps(pick)] * 2
            await drive(runner)
            receipt = (await client.get(path)).json()
            assert receipt["outcome"] == "plan", receipt
            if not index:
                qualified.remove(expert.reference)
                if from_directory:
                    review["previous"] = tid

                    def selected(pin, node="n1"):
                        return {"node": node, "method": pin.model_dump(mode="json")}

                    for invalid in (
                        selected(expert.reference),
                        selected(ctx.leaf.reference, "n1_99"),
                    ):
                        refused = await client.put(
                            path, json={**review, "node_method": invalid}
                        )
                        assert refused.status_code == 409, refused.text
                    review["node_method"] = selected(ctx.leaf.reference)
                else:
                    review.update(
                        previous=tid, clarification="[n1] Replace the withdrawn method."
                    )
        assert receipt["selection"]["steps"][0]["method"] == alias


async def test_adopted_instruction_plan_has_one_executor_and_its_own_approval(
    db, monkeypatch
):
    from test_formal_instruction_trial_db import fixed_instruction_plan
    from test_workbench_ledger_db import OWNER

    stack, factory, _, leaf, _, _ = await fixed_instruction_plan(
        db, "complete", registered=True
    )
    request = receipt_proposal()
    request["step"].update(
        task="Check status", inputs={"status": {"source": "caller", "name": "status"}}
    )
    async with selected_match(
        db, monkeypatch, leaf, {leaf.reference}, OWNER, factory, planning_choice=request
    ) as match:
        client, path, selection, runner, scoped, model = match
        stack.driver.formal = lambda repo: scoped(repo).formal_sources
        runner.instructions = stack.driver
        p = path + "/temporary-plan"
        review = {"review_digest": selection["review_digest"]}
        started = await client.put(p, json=review)
        assert started.status_code == 200, started.text
        await drive(runner)
        sketch = (await client.get(p)).json()
        assert sketch["outcome"] == "plan", sketch
        accepted = await client.put(
            p + "/adoption",
            json={
                **review,
                "sketch_digest": sketch["sketch_digest"],
                "review": {**confirmed_receipt(), "step_text": {"n1": "Check status"}},
            },
        )
        assert accepted.status_code == 200, accepted.text
        sent = len(stack.provider_requests)
        body = {
            **review,
            "model_choices": {},
            "accounts": {},
            "materials": {},
            "budget_limit": "1",
            "expected_revision": 0,
            "values": {"status": "awaiting review"},
        }
        saved = await client.put(path + "/preparation", json=body)
        assert saved.status_code == 200, saved.text
        view = (await client.get(path + "/execution-preview?revision=1")).json()
        assert not view["issues"] and not view["dispatch_gap"], view
        [executor] = view["model_rows"]
        assert executor["role"] == "executor" and executor["source"] == "default"
        assert len(model.turn_inputs) == 1 and len(stack.provider_requests) == sent
        command = {
            "revision": 1,
            "resources": [{"scope_id": s["resource_id"]} for s in view["steps"]],
            "preview_digest": view["preview_digest"],
        }
        confirmed = await client.put(path + "/execution", json=command)
        assert confirmed.status_code == 200, confirmed.text
        await drive(runner)
        async with db() as session:
            repo = WorkbenchRepository(session)
            [attempt] = await repo.list_attempts(confirmed.json()["task_id"])
            quote = attempt["refs"]["instruction_quote"]
            assert (
                quote["credential_id"] == executor["selected"]["credential_id"]
                and quote["model_source"] == "default"
            )
            assert len(stack.provider_requests) == sent
