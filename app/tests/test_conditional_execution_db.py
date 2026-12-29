"""Condition precedes approval. Recovery proves the same path before releasing results."""

from copy import deepcopy

import pytest
from formal_plan_support import advance, freeze, setup_plan
from test_formal_execution_db import approve
from test_workbench_ledger_db import db as db

from app.application.workbench.formal_test_runs import FormalExecutions
from app.application.workbench.test_runs import KnowbotTestConductor
from app.bootstrap.workbench import workbench_stores
from app.domain.workbench.formal_method_execution_generated import (
    FormalMethodExecutionRequest,
    FormalTestSuiteDraft,
)
from app.infrastructure.workbench.repository import WorkbenchRepository


async def guarded(
    db, *, expected="test@example.test", pointer="", both=False, trailing=False
):
    ctx = await setup_plan(db, accept=False)
    document = ctx.request.model_dump(mode="json", by_alias=True)
    graph = document["draft"]["definition"]["procedure"]
    step = next(s for s in graph["steps"] if s["id"] == "second")
    step.update(
        always_required=False,
        required_when="Only for the requested recipient",
        artifact_guard=dict(
            step="first", output="receipt", pointer=pointer, op="eq", value=expected
        ),
    )
    graph["exports"]["final_receipt"]["step"] = "first"
    if trailing:
        last = deepcopy(step)
        last.pop("artifact_guard")
        last.update(
            id="third",
            always_required=True,
            required_when="Always",
            depends_on=["first", "second"],
        )
        graph["steps"].append(last)
        graph.update(max_steps=3, max_expansions=4)
        graph["exports"]["final_receipt"]["step"] = "third"
    if both:
        suite = document["execution"]["suite"]
        suite.pop("digest")
        second = deepcopy(suite["cases"][0])
        second["case_id"] = "other"
        second["input"]["values"]["to"] = "other@example.test"
        second["expected"]["assertions"][0]["value"] = "other@example.test"
        suite["cases"].append(second)
        document["execution"]["suite"] = (
            FormalTestSuiteDraft.model_validate(suite).freeze().model_dump(mode="json")
        )
    ctx.request = FormalMethodExecutionRequest.model_validate(document)
    async with db() as session:
        repo = WorkbenchRepository(session)
        result = await FormalExecutions(repo, ctx.factory(repo)).accept(
            ctx.request, caller="knowlab"
        )
        assert result["status"] == "pending", result
    return ctx


@pytest.mark.parametrize(
    ("expected", "pointer", "state"),
    [
        ("test@example.test", "", "met"),
        ("other@example.test", "", "unmet"),
        ("test@example.test", "/wrong", "invalid"),
    ],
)
async def test_condition_before_approval_and_after_restart(
    db, expected, pointer, state
):
    ctx = await guarded(db, expected=expected, pointer=pointer)
    first = await advance(db, ctx)
    assert len(first["actions"]) == 1
    task_id = first["cases"][0]["task_id"]
    await approve(db, ctx.request, ctx.factory, first)
    ctx.conductor = KnowbotTestConductor(
        workbench_stores(db), formal_capabilities=ctx.factory
    )
    result = await advance(db, ctx)
    assert len(ctx.remote.calls) == 1
    if state == "met":
        assert len(result["actions"]) == 1, result
        await approve(db, ctx.request, ctx.factory, result)
        result = await advance(db, ctx)
    assert not result["actions"]
    assert result["status"] == "failed" and result["admission"]["receipt"] is None
    [case] = result["cases"]
    assert case["status"] == ("failed" if state == "invalid" else "passed")
    assert case["conditions"] == [
        dict(
            step=2,
            source=1,
            version=1,
            state=state,
            reason="invalid_pointer" if state == "invalid" else "compared",
        )
    ]
    if state != "invalid":
        assert "补充独立样例" in str(result["admission"]["details"])
    async with db() as session:
        repo = WorkbenchRepository(session)
        task = await repo.get_task(task_id)
        receipts = task["execution_policy"]["formal_frontier"]["conditions"]
        assert set(receipts) == {"second"} and receipts["second"]["state"] == state
        attempts = await repo.list_attempts(task_id)
        assert len(attempts) == len(ctx.remote.calls) == (2 if state == "met" else 1)
        assert (
            receipts["second"]["artifact"]["digest"]
            == attempts[0]["output_artifacts"][0]["digest"]
        )
        assert receipts["second"]["definition"] == task["pack_digest"]


@pytest.mark.parametrize("trailing", [False, True])
async def test_both_outcomes_required_before_sealing_and_checked_again(
    db, monkeypatch, trailing
):
    from method_access_support import ACCESS

    from app.application.workbench import formal_conditions
    from app.application.workbench.formal_orchestration_execution import (
        accepted_outputs,
    )
    from app.domain.workbench.capabilities import CapabilityError
    from app.domain.workbench.formal_execution import execution_steps, host_snapshot

    monkeypatch.setitem(
        ACCESS["resources"][0], "values", ["test@example.test", "other@example.test"]
    )
    ctx = await guarded(db, both=True, trailing=trailing)
    expected_calls = 5 if trailing else 3
    seen = set()
    for _ in range(expected_calls):
        report = await advance(db, ctx)
        assert report["actions"], [(r["detail"], r["outcome"]) for r in report["cases"]]
        action = report["actions"][0]
        assert action["call_id"] not in seen
        seen.add(action["call_id"])
        await approve(db, ctx.request, ctx.factory, report)
    final = await advance(db, ctx)
    assert final["status"] == "passed", final
    assert len(ctx.remote.calls) == expected_calls
    assert [row["conditions"][0]["state"] for row in final["cases"]] == ["met", "unmet"]
    frozen = freeze(ctx.request, final)
    async with db() as session:
        repo = WorkbenchRepository(session)
        task = await repo.get_task(final["cases"][1]["task_id"])
        snapshot = host_snapshot(task)
        steps = execution_steps(snapshot)
        outputs, versions, skipped = await accepted_outputs(
            repo, task, snapshot, len(steps)
        )
        assert skipped == {"second"}
        events = await repo.list_task_events(
            str(task["id"]), types=("formal/condition",)
        )
        assert [e["payload"] for e in events] == final["cases"][1]["conditions"]
        for field, value in (
            ("state", "met"),
            ("definition", "0" * 64),
            ("task_id", "foreign"),
            ("artifact", dict(versions[0], version=2)),
        ):
            changed = deepcopy(task)
            changed["execution_policy"]["formal_frontier"]["conditions"]["second"][
                field
            ] = value
            with pytest.raises(CapabilityError):
                formal_conditions.verify_path(changed, steps, outputs, versions)
        await ctx.factory(repo).formal_sources.register(frozen, caller="knowlab")
