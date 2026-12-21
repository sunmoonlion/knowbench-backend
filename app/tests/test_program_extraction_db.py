"""A host-only author trial with a bounded Codex step and one isolated script."""

import json
from decimal import Decimal

import pytest
from formal_model_support import ModelServer, model_runner, pending_model_call
from formal_plan_support import freeze
from sqlalchemy import text
from test_capabilities_db import OWNER
from test_formal_execution_db import approve, settle, status
from test_formal_script_execution_db import collect_script, script_setup
from test_script_holds_db import Receiver, enable_trial_author
from test_workbench_ledger_db import db as db
from test_workbench_task_runtime_db import close

from app.application.workbench.formal_method_catalog import FormalMethodCatalog
from app.application.workbench.formal_model_execution import FormalModelExecution
from app.application.workbench.usage_reporting import deliver
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.formal_method_execution_generated import (
    FormalMethodExecutionRequest,
    FormalTestSuiteDraft,
)
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.usage_outbox import UsageQueue


async def setup_extraction(db, fake):
    template, direct, _, executor = await script_setup(
        db, registered=True, accept=False
    )
    doc = template.model_dump(mode="json", by_alias=True)
    p = doc["draft"]["definition"]["procedure"]
    p.update(
        program_extraction={"anchors": {"to": "收件标识"}},
        max_model_turns=1,
        ai_role="executor",
    )
    suite = doc["execution"]["suite"]
    suite.pop("digest")
    suite["cases"][0]["input"] = {
        "values": {},
        "program_excerpt": {
            "reference": "private-123",
            "text": "示例原件\n收件标识：example",
        },
    }
    doc["execution"].update(
        suite=FormalTestSuiteDraft.model_validate(suite)
        .freeze()
        .model_dump(mode="json"),
        model_probe={"max_turns": 1, "max_method_calls": 1},
    )
    req = FormalMethodExecutionRequest.model_validate(doc)

    def factory(repo):
        service = direct(repo)
        service.runtime_url = "http://testserver/api/mcp/capabilities"
        return service

    async with db() as session:
        sandbox = await WorkbenchRepository(session).current_sandbox(OWNER)
        assert sandbox
    conductor, runner = await model_runner(db, fake, req, factory, sandbox["id"])
    return req, factory, conductor, runner, executor


async def test_extraction_dispatch_approval_usage_and_retained_evidence(db):
    fake, runner = ModelServer(), None
    fake.arguments = {"to": {"value": "example", "line": 2}}
    await fake.start()
    try:
        req, factory, conductor, runner, executor = await setup_extraction(db, fake)
        await conductor.advance(str(req.run_id))
        await runner.run_once()
        task_id, call = await pending_model_call(db, req)
        assert call, (fake.failures, fake.responses, await status(db, req, factory))
        from app.domain.workbench.capability_contract import Call
        from app.domain.workbench.skill_execution import public_call

        preview = public_call(call)
        Call.model_validate(preview)
        assert "extraction_event" not in preview["detail"]
        assert not executor.calls
        assert call["detail"]["arguments"] == {"to": "example"}
        assert call["detail"]["extraction_event"] == fake.arguments
        assert "private-123" not in fake.turn_inputs[0]
        pending = await status(db, req, factory)
        assert pending["cases"][0]["program_trace"]["lines"] == {"to": 2}
        from app.domain.workbench.script_pricing import script_preview_matches

        subject = pending["actions"][0]["subject"]
        assert script_preview_matches(subject, call["detail"])
        assert not script_preview_matches(
            dict(
                subject,
                data_transfer={
                    **subject["data_transfer"],
                    "destination": "https://other.example.test",
                },
            ),
            call["detail"],
        )
        assert not script_preview_matches(dict(subject, arguments={}), call["detail"])
        async with db.begin() as session:
            await session.execute(
                text(
                    "UPDATE workbench_interactions SET prompt=jsonb_set(prompt, "
                    "'{subject,data_transfer,destination}', to_jsonb('https://other.example.test'::text)) "
                    "WHERE id=:id AND status='pending'"
                ),
                {"id": call["interaction_id"]},
            )
        with pytest.raises(Forbidden, match="Review the current program"):
            await approve(db, req, factory, pending)
        assert not executor.calls
        async with db.begin() as session:
            repo = WorkbenchRepository(session)
            assert (await repo.capability_call(OWNER, call["id"]))[
                "status"
            ] == "awaiting_approval"
            await session.execute(
                text(
                    "UPDATE workbench_interactions SET prompt=jsonb_set(prompt, "
                    "'{subject,data_transfer,destination}', to_jsonb(CAST(:destination AS text))) "
                    "WHERE id=:id AND status='pending'"
                ),
                {
                    "id": call["interaction_id"],
                    "destination": subject["data_transfer"]["destination"],
                },
            )
        await approve(db, req, factory, pending)
        await collect_script(db, factory)
        await runner.wait_drivers(timeout=30)
        await FormalModelExecution(runner.stores, None, factory).drive(task_id)
        assert len(fake.turn_inputs) == len(executor.calls) == 1
        await settle(conductor, req)
        result = await status(db, req, factory)
        assert result["status"] == "passed", (result, fake.failures, fake.responses)
        charges = result["program_charges"]
        assert Decimal(charges["program"]) == Decimal("0.04")
        assert Decimal(charges["model"]) > 0
        assert charges["pending"] is True
        case = result["cases"][0]
        assert case.get("caller", "host") == "host"
        assert case["program_trace"]["executor"] == "codex"
        assert case["program_trace"]["lines"] == {"to": 2}
        assert case["model_trace"]["tool_call_id"]
        [reply] = fake.responses
        [content] = reply["result"]["content"]
        assert json.loads(content["text"]) == {
            "call_id": case["call_id"],
            "status": "succeeded",
        }
        async with db() as session:
            repo = WorkbenchRepository(session)
            run = await repo.get_test_run(str(req.run_id))
            assert run
            approved = FormalMethodExecutionRequest.model_validate(run["request"])
            task = await repo.get_task(task_id)
            entries = await repo.script_budget_entries(call["id"])
            assert Decimal(task["budget"]["reserved"]) == 0
            assert Decimal(task["budget"]["used"]) > entries["consume"]["amount"] > 0
            svc = factory(repo)
            frozen = freeze(approved, result)
            await svc.formal_sources.register(frozen, caller="knowlab")
            catalog = FormalMethodCatalog(repo, svc.formal_sources, svc.operations)
            verified = await catalog.resolve_owned(OWNER, frozen.reference)
            assert verified.frozen == frozen
    finally:
        if runner:
            await close(runner)
        await fake.close()


@pytest.mark.parametrize("line,value", [(1, "example"), (2, "other")])
async def test_unverified_extraction_has_no_approval_or_script_call(db, line, value):
    fake, runner = ModelServer(), None
    fake.arguments = {"to": {"value": value, "line": line}}
    await fake.start()
    try:
        req, factory, conductor, runner, executor = await setup_extraction(db, fake)
        await conductor.advance(str(req.run_id))
        await runner.run_once()
        task_id, call = await pending_model_call(db, req)
        assert call is None
        await runner.wait_drivers(timeout=30)
        await FormalModelExecution(runner.stores, None, factory).drive(task_id)
        await settle(conductor, req)
        result = await status(db, req, factory)
        assert result["status"] == "failed" and not result["actions"]
        assert Decimal(result["spent"]) > 0 and not result["admission"]["receipt"]
        charges = result["program_charges"]
        assert Decimal(charges["model"]) == Decimal(result["spent"])
        assert Decimal(charges["program"]) == 0 and charges["pending"] is True
        assert await status(db, req, factory) == result
        async with db() as session:
            repo = WorkbenchRepository(session)
            assert not await repo.capability_calls(
                OWNER, (await repo.get_task(task_id))["session_id"]
            )
        await enable_trial_author(db)
        queue, receiver = UsageQueue(db), Receiver()
        assert await deliver(queue, receiver)
        assert not await deliver(queue, receiver)
        assert receiver.amount is not None
        latest = await status(db, req, factory)
        assert latest == {**result, "program_charges": {**charges, "pending": False}}
        async with db.begin() as s:
            repo = WorkbenchRepository(s)
            assert (
                await repo.program_trial_usage(str(req.method_id), str(req.run_id))
                == []
            )
            await repo.purge_test_run(str(req.run_id))
        assert await status(db, req, factory) == latest
        # A malformed, moved, or unrelated meter cannot turn into a confirmed
        # charge by subtracting the other component from the run total.
        from app.application.workbench.formal_test_runs import FormalExecutions

        for fault, usable in (
            ("ack=ack-'evidence'", True),
            ("ack=jsonb_set(ack,'{amount}','\"0.000001\"')", True),
            ("fact=jsonb_set(fact,'{attempt}','\"another\"')", False),
            ("fact=jsonb_set(fact,'{estimate}','\"0.000001\"')", False),
            ("fact=jsonb_set(fact,'{source}','\"knowbench\"')", False),
        ):
            async with db() as s:
                repo = WorkbenchRepository(s)
                async with repo.transaction():
                    savepoint = await s.begin_nested()
                    await s.execute(text("UPDATE workbench_usage_outbox SET " + fault))
                    tampered = await FormalExecutions(repo, factory(repo)).status(
                        req.owner_subject, str(req.run_id), caller="knowlab"
                    )
                    assert tampered == {
                        **result,
                        "program_charges": charges
                        if usable
                        else {"program": None, "model": None, "pending": True},
                    }
                    await savepoint.rollback()
        assert await status(db, req, factory) == latest
        assert len(fake.turn_inputs) == 1 and fake.responses and not fake.failures
        assert not executor.calls
    finally:
        if runner:
            await close(runner)
        await fake.close()
