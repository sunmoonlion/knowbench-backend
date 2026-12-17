from decimal import Decimal

import pytest
from test_referenced_method_catalog import manifest
from test_workbench_expert_data_db import (
    PROPOSED,
    A,
    StepZero,
    asked,
    known,
    reviewed_post,
)  # noqa: F401
from test_workbench_expert_data_db import db as db
from test_workbench_expert_data_db import make_client as make_client
from test_workbench_expert_data_db import world as world

from app.application.workbench.expert_desk import ExpertDesk
from app.application.workbench.ledger import Ledger
from app.application.workbench.task_runtime import TaskRuntime
from app.application.workbench.turn import TurnResult
from app.bootstrap.workbench import workbench_store, workbench_stores
from app.domain.workbench.method_plan import PLAN_ARTIFACT, PLAN_STEP


@pytest.mark.parametrize(
    "failure", [None, "repeated_result", "time_limit", "stop_unconfirmed"]
)
async def test_unseeded_data_phase_never_looks_like_scope_or_retries_itself(
    make_client,
    db,
    world,
    monkeypatch,
    failure,
):
    world["doc"] = {**manifest(), "bindings": []}
    original = StepZero.run_turn
    seen = []

    async def turn(self, thread_id, text_, *, timeout=0):  # noqa: ASYNC109
        task_id = text_.split('task="', 1)[1].split('"', 1)[0]
        async with db() as s:
            repo = workbench_store(s)
            assert await repo.list_task_data(task_id) == []
            view = await ExpertDesk(repo).steps(task_id, owner_actor_id=A)
            assert view["position"] is None
            assert view["now"]["step"]["title"] == "定数据"
            assert all(step["status"] == "pending" for step in view["steps"])
        seen.append(text_)
        assert "empty inputs list is normal" in text_
        if failure:
            return TurnResult(
                turn_id="guard-turn",
                final_text="正在查数据",
                tokens={},
                cost=Decimal("0.05"),
                error=f"data_planning_{failure}",
                planning_failure=None if failure == "stop_unconfirmed" else failure,
                planning_stop_unconfirmed=failure == "stop_unconfirmed",
            )
        return await original(self, thread_id, text_, timeout=timeout)

    monkeypatch.setattr(StepZero, "run_turn", turn)
    await known(db)
    async with make_client(A) as http:
        task_id, driver, state = await asked(
            http, db, world, "unseeded-data", PROPOSED[:1]
        )
        assert state == ("FAILED" if failure == "stop_unconfirmed" else "WAITING")
        run = (await http.get(f"/api/workbench/tasks/{task_id}/steps")).json()
        assert run["position"] is None
        assert all(
            s["status"] == ("not_reached" if state == "FAILED" else "pending")
            for s in run["steps"]
        )
        assert not world["supply"].submitted
        async with db() as s:
            repo = workbench_store(s)
            task = await repo.get_task(task_id)
            assert task["current_step"] == 0
            assert sorted(a["step_id"] for a in await repo.list_attempts(task_id)) == [
                PLAN_STEP,
                "data-plan",
            ]
            if failure:
                if failure == "stop_unconfirmed":
                    assert task["original_input"]["client_context"]["turn_open"]
                    assert Decimal(str(task["budget"]["used"])) == Decimal("0.02")
                    (data,) = [
                        a
                        for a in await repo.list_attempts(task_id)
                        if a["step_id"] == "data-plan"
                    ]
                    held = data["refs"]["usage_pending"]
                    assert (
                        held["turn_id"] == "guard-turn"
                        and held["reported_cost"] == "0.05"
                    )
                    assert (
                        Decimal(task["budget"]["reserved"])
                        == Decimal(held["reserved"])
                        >= Decimal("0.05")
                    )
                    assert run["task"]["budget"]["spent"] is None
                else:
                    assert Decimal(str(task["budget"]["used"])) == Decimal(
                        "0.02"
                    ) + Decimal("0.05")
                    assert task["waiting_reason"] == "INPUT"
                    review = await ExpertDesk(repo).review(
                        str(task["active_interaction_id"]), owner_actor_id=A
                    )
                    assert review["where"]["step"] is None
                    assert review["pending"]["title"] == "数据准备已暂停"
            else:
                assert task["waiting_reason"] == "DATA"
        if not failure:
            response = await reviewed_post(
                http, f"/api/workbench/tasks/{task_id}/data-requests/confirm", json={}
            )
            assert response.status_code == 200, response.text
            async with db() as s:
                repo = workbench_store(s)
                assert len(await repo.list_task_data(task_id)) == 1
                task = await repo.get_task(task_id)
                assert task["state"] == "VALIDATING"
                assert (await repo.get_task_resolution(task_id))["status"] == "ready"
        else:
            # Scheduler polling does not launch a paid retry or accept partial requirements.
            await TaskRuntime(workbench_stores(db), driver, records=True).drive(task_id)
            assert len(seen) == 1
            if failure in ("repeated_result", "time_limit"):
                async with db() as s:
                    repo = workbench_store(s)
                    events = await repo.list_task_events(
                        task_id, types=("interaction/opened",)
                    )
                    opened = events[-1]["payload"]
                    interaction = await repo.get_interaction(opened["interaction_id"])
                    await Ledger(repo).respond_interaction(
                        opened["interaction_id"],
                        token=opened["token"],
                        owner_actor_id=A,
                        subject_digest=interaction.get("subject_digest"),
                        response={
                            "decision": "rework"
                            if failure == "repeated_result"
                            else "stop"
                        },
                    )
                await TaskRuntime(workbench_stores(db), driver, records=True).drive(
                    task_id
                )
                assert len(seen) == (2 if failure == "repeated_result" else 1)


@pytest.mark.parametrize("proposal", ["", "只分析历史营收"])
async def test_scope_mismatch_pauses_before_data_and_does_not_accept_empty_plan(
    make_client,
    db,
    world,
    monkeypatch,
    proposal,
):
    import json

    async def decline(self, thread_id, text_, *, timeout=0):  # noqa: ASYNC109
        self.texts.append(text_)
        return TurnResult(
            turn_id="scope-review",
            final_text=json.dumps(
                {
                    "out_of_scope": True,
                    "reason": "所要求的DCF不在范围内",
                    "suggestion": "可提交创意",
                    "proposed_question": proposal,
                }
            ),
            tokens={},
            cost=Decimal("0.02"),
        )

    monkeypatch.setattr(StepZero, "run_turn", decline)
    await known(db)
    async with make_client(A) as http:
        task_id, driver, state = await asked(
            http, db, world, "scope-before-data", PROPOSED[:1]
        )
        assert state == "WAITING"
        assert not world["supply"].submitted
        async with db() as s:
            repo = workbench_store(s)
            task = await repo.get_task(task_id)
            assert task["waiting_reason"] == "INPUT"
            assert task["current_step"] == 0
            assert Decimal(str(task["budget"]["used"])) == Decimal("0.02") * 2
            assert (await repo.get_task_resolution(task_id))["status"] == "planning"
            item = await repo.get_interaction(str(task["active_interaction_id"]))
            options = [o["id"] for o in item["prompt"]["options"]]
            assert options == (["proceed", "stop"] if proposal else ["stop"])
            assert item["prompt"]["subject"]["proposed_question"] == proposal
            assert [
                row["name"] for row in await repo.list_artifacts_with_content(task_id)
            ] == [PLAN_ARTIFACT]
        await TaskRuntime(workbench_stores(db), driver, records=True).drive(task_id)
        assert (
            len(driver.texts) == 1
        )  # Waiting/polling is not consent or a new paid turn.
