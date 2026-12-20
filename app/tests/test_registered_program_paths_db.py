"""Two independent author trials on one immutable program, through the provisioner."""

import os
from decimal import Decimal
from uuid import uuid4

import pytest
from examples.fulfillment.prepare import arguments
from formal_model_support import ModelServer, model_runner, pending_model_call
from test_capabilities_db import OWNER, service
from test_formal_execution_db import approve, settle, status
from test_formal_method_admission_db import setup as admission_setup
from test_formal_method_admission_db import validation_request
from test_formal_script_execution_db import TARIFF, collect_script
from test_fulfillment_example import document, program
from test_program_contracts import DATE_DIFFERENCE_PROGRAM, date_difference_contract
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed
from test_workbench_task_runtime_db import close

from app.application.workbench.formal_test_runs import FormalExecutions
from app.application.workbench.test_runs import KnowbotTestConductor
from app.bootstrap.workbench import workbench_stores
from app.domain.workbench.formal_method_execution_generated import (
    FormalMethodExecutionRequest,
    FormalTestSuiteDraft,
)
from app.domain.workbench.registry_sources import SourceDraft
from app.domain.workbench.script_pricing import ScriptOperation
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.skill_executor import SkillExecutor


def example(name):
    if name == "fulfillment":
        return program(), arguments(), document("expected"), "as_of"
    return (
        SourceDraft(
            kind="script",
            name="日期差",
            content=DATE_DIFFERENCE_PROGRAM,
            program_contract=date_difference_contract(),
        ),
        {"start_date": "2026-12-17", "end_date": "2026-12-20"},
        {"days": 3},
        "end_date",
    )


def trial(source, contract, env, values, expected, field=None):
    cmd = validation_request(source).model_dump(mode="json", by_alias=True)
    definition = cmd["draft"]["definition"]
    access = ScriptOperation.author_access(TARIFF, contract)
    assert access
    definition["access_requirements"] = [access.model_dump(mode="json")]
    definition["capability_declaration"].update(
        title=contract.purpose,
        purpose=contract.purpose,
        applies_when=["输入已获核准"],
        promises={"report": "返回核验结果"},
    )

    def ports(schema):
        return {
            key: dict(
                description=key,
                required=True,
                on_missing="fail",
                meaning={},
                schema=value,
            )
            for key, value in schema["properties"].items()
        }

    p = definition["procedure"]
    p["implementation"]["requirement_ids"] = [access.requirement_id]
    p.update(
        inputs=ports(contract.input_schema),
        outputs=ports(contract.output_schema),
        instructions=contract.purpose,
        stop_conditions=["材料不明确或已返回结果"],
    )
    definition["how_to_validate"][0].update(
        promise_id="report", outputs=list(p["outputs"]), check="与独立预期逐项核对"
    )
    inputs = {"values": dict(values)}
    if field:
        p.update(
            program_extraction={"anchors": {field: "核对截止日"}},
            max_model_turns=1,
            ai_role="executor",
        )
        inputs["values"].pop(field)
        inputs["program_excerpt"] = {
            "reference": "本次交接单",
            "text": "核对请求\n核对截止日：2026年12月20日",
        }
    suite = FormalTestSuiteDraft.model_validate(
        dict(
            suite_id=str(uuid4()),
            version=1,
            cases=[
                dict(
                    case_id="program",
                    input=inputs,
                    repetitions=1,
                    minimum_passes=1,
                    expected=dict(
                        outcome="succeeded",
                        assertions=[dict(kind="equals", pointer="", value=expected)],
                    ),
                )
            ],
        )
    ).freeze()
    execution = dict(
        suite=suite.model_dump(mode="json"),
        runner=dict(kind="user", environment_id=env, workspace_root="/home/u/research"),
        budget=dict(limit="3", currency="CNY"),
        timeout_seconds=60,
        max_wait_seconds=120,
    )
    if field:
        execution["model_probe"] = dict(max_turns=1, max_method_calls=1)
    cmd.update(contract="knowlab/formal-method-execution/v1", execution=execution)
    return FormalMethodExecutionRequest.model_validate(cmd)


async def exercise(db, req, conductor, factory, values, runner=None):
    await conductor.advance(str(req.run_id))
    if runner:
        await runner.run_once()
        _, call = await pending_model_call(db, req)
        assert call
    waiting = await status(db, req, factory)
    [action] = waiting["actions"]
    subject = action["subject"]
    assert subject["arguments"] == values
    assert req.draft.source
    assert subject["registered_source"]["digest"] == req.draft.source.digest
    await approve(db, req, factory, waiting)
    await collect_script(db, factory)
    if runner:
        await runner.wait_drivers(timeout=30)
    await settle(conductor, req)
    report = await status(db, req, factory)
    assert report["status"] == "passed", report.get("error")
    [case] = report["cases"]
    charges = report["program_charges"]
    assert Decimal(charges["program"]) > 0
    assert (Decimal(charges["model"]) > 0) == bool(runner)
    async with db() as session:
        repo = WorkbenchRepository(session)
        [row] = await repo.list_test_cases(str(req.run_id))
        [call] = await repo.capability_calls(OWNER, row["session_id"])
        assert (
            str(call["id"]) == str(action["call_id"]) and call["status"] == "succeeded"
        )
        outputs = await repo.get_test_case_outputs(str(req.run_id), row["case_id"])
        assert outputs == req.execution.suite.cases[0].expected.assertions[0].value
        return case["program_trace"], outputs


@pytest.mark.skipif(
    not os.environ.get("SCRIPT_TEST_PROVISIONER_URL"),
    reason="requires local isolated provisioner",
)
@pytest.mark.parametrize("name", ["dates", "fulfillment"])
async def test_registered_program_paths(db, name):
    draft, values, expected, field = example(name)
    await admission_setup(db)
    env, sandbox, _ = await seed(db)
    executor = SkillExecutor(
        os.environ["SCRIPT_TEST_PROVISIONER_URL"],
        os.environ["SCRIPT_TEST_PROVISIONER_TOKEN"],
    )

    def factory(repo):
        svc = service(repo)
        svc.operations.script_tariff = TARIFF.model_copy(
            update={"provisioner_url": executor.url}
        )
        svc.script_executor = executor
        svc.runtime_url = "http://testserver/api/mcp/capabilities"
        return svc

    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await repo.register_direct_revision(OWNER, uuid4(), 1, draft)
        svc = factory(repo)
        [source] = [
            r
            for r in (await svc.formal_sources.sources("author"))["items"]
            if r["kind"] == "registered_script"
        ]
        assert draft.program_contract
        assert source["entry"] == draft.program_contract.entrypoint.path
        direct = trial(source, draft.program_contract, env, values, expected)
        await FormalExecutions(repo, svc).accept(direct, caller="knowlab")

    conductor = KnowbotTestConductor(workbench_stores(db), formal_capabilities=factory)
    first, outputs = await exercise(db, direct, conductor, factory, values)
    assert first["executor"] == "runtime"
    req = trial(source, draft.program_contract, env, values, expected, field)
    fake, runner = ModelServer(), None
    fake.arguments = {field: dict(value=values[field], line=2)}
    await fake.start()
    try:
        conductor, runner = await model_runner(db, fake, req, factory, sandbox)
        second, actual = await exercise(db, req, conductor, factory, values, runner)
        assert second["executor"] == "codex" and second["lines"] == {field: 2}
        assert first["arguments_digest"] == second["arguments_digest"]
        assert actual == outputs
        assert len(fake.turn_inputs) == 1 and not fake.failures
    finally:
        if runner:
            await close(runner)
        await fake.close()
