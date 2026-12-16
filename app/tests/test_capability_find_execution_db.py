"""Manual author trials preserve the original question and require no directory search."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from bound_session_fixture import seed_bound_project
from internal_task_fixture import seed_task, trial_snapshot
from test_knowbot_test_runs_db import (
    ENV,
    WORKSPACE,
    setup_test_computer,
)
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db  # noqa: F401
from test_workbench_task_runtime_db import ScriptedAppServer

from app.domain.workbench.errors import IdempotencyConflict
from app.domain.workbench.test_runs import trial_profile_id
from app.infrastructure.workbench.repository import WorkbenchRepository

QUESTION = "核对文件并复核，交付报告。"


async def test_manual_expert_enters_delegation_without_directory_or_model_matching(db):
    doc = json.loads(
        (
            Path(__file__).parent / "fixtures/capability-methods-manifest.json"
        ).read_text()
    )
    doc["rule_sources"] = [
        {"rule": "合成核对", "source": "user_confirmed", "ref": "synthetic:test"}
    ]
    fake = ScriptedAppServer([])
    await fake.start()
    try:
        await setup_test_computer(db, fake)
        async with db() as session:
            repo = WorkbenchRepository(session)
            project = await seed_bound_project(
                repo,
                owner_actor_id=OWNER,
                environment_id=ENV,
                workspace_root=WORKSPACE,
                path="manual-declaration",
            )
            args = dict(
                owner_actor_id=OWNER,
                project_id=project["id"],
                question=QUESTION,
                idempotency_key="manual-without-ai",
                profile_id=trial_profile_id("manual"),
                snapshot=trial_snapshot(doc),
            )
            made = await seed_task(repo, **args)
            same = await seed_task(repo, session_id=made["session_id"], **args)
            assert not same["created"] and same["task_id"] == made["task_id"]
            changed = replace(args["snapshot"], digest="sha256:" + "f" * 64)
            with pytest.raises(IdempotencyConflict):
                await seed_task(
                    repo,
                    session_id=made["session_id"],
                    **(args | {"snapshot": changed}),
                )
            task = await repo.get_task(made["task_id"])
            brief = task["original_input"]["task_requirements"]
            assert brief["selection_basis"] == "manual"
            assert brief["match_task_id"] is None
            assert brief["requirements"][0]["statement"] == QUESTION
            assert not fake.turn_inputs
    finally:
        await fake.close()
