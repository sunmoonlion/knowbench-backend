"""Author trial through the real queue and runner with synthetic data."""

import pytest
from internal_task_fixture import seed_data_trial
from knowbot_fixtures import KNOWBOT
from test_referenced_method_catalog import manifest
from test_workbench_expert_data_db import FakeKnowbase
from test_workbench_ledger_db import db as db

from app.domain.workbench.knowbots import manifest_digest
from app.infrastructure.workbench.repository import WorkbenchRepository


@pytest.mark.parametrize("review", [False, True])
async def test_author_trial_runner_executes_selected_methods_and_data_stage(db, review):
    from bound_session_fixture import seed_bound_project
    from method_plan_fixtures import proposal
    from test_knowbot_test_runs_db import (
        ENV,
        WORKSPACE,
        close,
        drive,
        runner_for,
        setup_test_computer,
    )
    from test_method_task_runtime_db import ROWS
    from test_workbench_ledger_db import OWNER
    from test_workbench_task_runtime_db import ScriptedAppServer

    from app.application.workbench.execution_plan import final_results

    plan = proposal(review=review)
    # Synthetic document is part of the question, so the data stage needs no new data.
    fake = ScriptedAppServer(
        [plan.model_dump_json(), "The question includes all input.", ROWS]
        + (['{"notes":"checked"}'] if review else [])
        + [ROWS]
    )
    await fake.start()
    runner = runner_for(db, records=True)
    try:
        await setup_test_computer(db, fake)
        doc = manifest()
        async with db() as session:
            repo = WorkbenchRepository(session)
            place = await seed_bound_project(
                repo,
                owner_actor_id=OWNER,
                environment_id=ENV,
                workspace_root=WORKSPACE,
                path="synthetic-review",
            )
            made = await seed_data_trial(
                repo,
                owner=OWNER,
                project=place["id"],
                question="Synthetic document: id=one. "
                + ("Review it." if review else "List it."),
                key="trial-dynamic-run",
                doc=doc,
                kb=FakeKnowbase(),
                expert_id=KNOWBOT,
            )
        await drive(runner)
        async with db() as session:
            repo = WorkbenchRepository(session)
            row = await repo.get_task(made["task_id"])
            assert row["state"] == "SUCCEEDED", (
                row["failure_reason"] if "failure_reason" in row else row["state"]
            )
            assert row["pack_source"] == "knowlab-test"
            assert row["pack_digest"] == manifest_digest(doc)
            assert row["accepted_plan_version"] == 1
            result = (await final_results(repo, row))["report"]
            assert result["content"] == {"rows": [{"id": "one"}]}
            attempts = await repo.list_attempts(made["task_id"])
            assert len(attempts) == (5 if review else 4)  # planning + data + methods
            assert (await repo.get_task_resolution(made["task_id"]))[
                "status"
            ] == "ready"
            data_prompt = str(fake.turn_inputs[1])
            # SDD 0051（所有者 11-07）：需求只说要什么，不叫模型先找供应商、不写渠道
            assert "discover_source_tools" not in data_prompt
            assert "metrics (chart-of-accounts codes" in data_prompt
    finally:
        await close(runner)
        await fake.close()
