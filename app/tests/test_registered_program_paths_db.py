"""Two independent author trials on one immutable program, through the provisioner."""

import json
import os
from decimal import Decimal
from uuid import uuid4

import pytest
from examples.fulfillment.prepare import arguments
from formal_model_support import ModelServer, model_runner, pending_model_call
from sqlalchemy import text
from test_capabilities_db import OWNER, service
from test_formal_execution_db import approve, settle, status
from test_formal_method_admission_db import setup as admission_setup
from test_formal_method_admission_db import validation_request
from test_formal_script_execution_db import (
    TARIFF,
    check_script_charge,
    collect_script,
    script_setup,
)
from test_fulfillment_example import document, expectation, multiple_entries, program
from test_program_contracts import DATE_DIFFERENCE_PROGRAM, date_difference_contract
from test_program_inbox_db import file_operations, listings
from test_trial_originals_db import BATCH, PACKS
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed
from test_workbench_task_runtime_db import close

from app.application.workbench import program_inbox as inbox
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
    if name in ("cli", "function:fulfillment"):
        return multiple_entries(), arguments(), document("expected"), "as_of"
    assert name == "dates"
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


def trial(source, contract, env, values, expected, field=None, *, files=()):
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
                required=key in schema["required"],
                on_missing="fail" if key in schema["required"] else "omit",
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
    execution: dict = dict(
        suite=suite.model_dump(mode="json"),
        runner=dict(kind="user", environment_id=env, workspace_root="/home/u/research"),
        budget=dict(limit="3", currency="CNY"),
        timeout_seconds=60,
        max_wait_seconds=120,
    )
    if field:
        execution["model_probe"] = dict(max_turns=1, max_method_calls=1)
    if files:
        execution["originals"] = [dict(case_id="program", repetition=1, files=files)]
    cmd.update(contract="knowlab/formal-method-execution/v1", execution=execution)
    return FormalMethodExecutionRequest.model_validate(cmd)


@pytest.mark.parametrize(
    "failure",
    [
        "cancel",
        "decline",
        "missing",
        "replaced",
        "revoked",
        "expired",
        "late",
        "late_partial",
        "late_wrong_environment",
    ],
)
async def test_formal_original_assignment_fails_closed(db, monkeypatch, failure):
    from app.domain.workbench.capabilities import CapabilityError
    from app.domain.workbench.script_pricing import script_preview_matches

    req, script, _, executor = await script_setup(
        db, registered=True, accept=False, operations=file_operations()
    )
    async with listings(db, monkeypatch, BATCH) as (svc, source, claims):

        def factory(repo):
            current = script(repo)
            current.browser_executor = source
            return current

        conductor = KnowbotTestConductor(
            workbench_stores(db), formal_capabilities=factory
        )
        pins = [
            (await inbox.decide(svc, *args, confirm)).pin() for args, confirm in claims
        ]
        raw = req.model_dump(mode="json", by_alias=True)
        case = req.execution.suite.cases[0]
        files = [p.reference().model_dump(mode="json") for p in pins]
        raw["execution"]["originals"] = [
            dict(case_id=case.case_id, repetition=1, files=files)
        ]
        req = FormalMethodExecutionRequest.model_validate(raw)
        rid = str(req.run_id)
        async with db() as s:
            repo = WorkbenchRepository(s)
            trials = FormalExecutions(repo, factory(repo))
            files[0]["basis"] = "0" * 64
            with pytest.raises(CapabilityError):
                await trials.accept(
                    FormalMethodExecutionRequest.model_validate(raw), caller="knowlab"
                )
            await trials.accept(req, caller="knowlab")
        await conductor.advance(rid)
        pending = await status(db, req, factory)
        [action] = pending["actions"]
        cid = action["call_id"]
        async with db() as s:
            repo = WorkbenchRepository(s)
            original = await repo.capability_call(OWNER, cid)
            assert script_preview_matches(action["subject"], original["detail"])
            assert not script_preview_matches(
                dict(action["subject"], program_files=[]), original["detail"]
            )
            assert not (await inbox.available(factory(repo), OWNER, None)).items
            resumed = await FormalExecutions(repo, factory(repo)).accept(
                req, caller="knowlab"
            )
            assert resumed["actions"][0]["call_id"] == cid
        if failure == "cancel":
            async with db() as s:
                repo = WorkbenchRepository(s)
                await FormalExecutions(repo, factory(repo)).cancel(
                    req.owner_subject, rid, caller="knowlab"
                )
        elif failure == "decline":
            await approve(db, req, factory, pending, decision="decline")
        elif failure.startswith("late"):
            await approve(db, req, factory, pending)
            await late_receipt(db, req, conductor, factory, executor, cid, failure)
        elif failure in ("revoked", "expired"):
            if failure == "revoked":
                async with db.begin() as s:
                    await s.execute(
                        text(
                            "update workbench_capability_assets set revision=revision+1 where kind='connection'"
                        )
                    )
            else:
                from unittest.mock import Mock

                monkeypatch.setattr(
                    inbox,
                    "datetime",
                    Mock(now=lambda _: max(p.expires_at for p in pins)),
                )
            assert not (await status(db, req, factory))["actions"]
            with pytest.raises(CapabilityError):
                await approve(db, req, factory, pending)
            async with db() as s:
                repo = WorkbenchRepository(s)
                await FormalExecutions(repo, factory(repo)).cancel(
                    req.owner_subject, rid, caller="knowlab"
                )
        else:
            await approve(db, req, factory, pending)
            [run] = executor.calls
            receipt = executor.receipts[run]["result"]["received_inputs"]
            assert len(receipt) == 5
            if failure == "missing":
                receipt.pop()
            else:
                receipt[-1]["sha256"] = "0" * 64
            await collect_script(db, factory)
        await settle(conductor, req)
        report = await status(db, req, factory)
        assert report["status"] in ("failed", "cancelled"), report["status"]
        assert not report["admission"]["receipt"]
        [row] = report["cases"]
        assert row["outcome"] != "succeeded"
        assert all(f["cleared_at"] for f in row["program_files"])
        transferred = failure in ("missing", "replaced") or failure.startswith("late")
        received = {"missing": 3, "replaced": 3, "late": 4, "late_partial": 3}
        assert sum(
            bool(f["program_received_at"]) for f in row["program_files"]
        ) == received.get(failure, 0)
        assert len(executor.calls) == int(transferred)
        assert source.sent == 4


async def late_receipt(db, req, conductor, factory, executor, cid, failure):
    """Cleanup can finish before an already dispatched job returns its evidence."""
    final = executor.receipts.pop(cid)
    if failure == "late_partial":
        final["result"]["received_inputs"].pop()
    if failure == "late_wrong_environment":
        final["result"]["environment"]["fingerprint"] = "0" * 64
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = factory(repo)
        await svc.delivery.cancel_script(OWNER, cid)
        await svc.delivery.reconcile_scripts()
        assert (await repo.capability_call(OWNER, cid))["status"] == "unknown"
        assert set(await repo.script_budget_entries(cid)) == {"reserve"}
    await settle(conductor, req)
    pending = await status(db, req, factory)
    assert pending["program_charges"] == {
        "pending": True,
        "model": None,
        "program": None,
    }
    assert Decimal(pending["spent"]) == 0
    [before] = pending["cases"]
    assert before["outcome"] != "succeeded"
    files = before["program_files"]
    assert all(f["cleared_at"] and not f["program_received_at"] for f in files)
    executor.receipts[cid] = final
    await collect_script(db, factory)
    async with db() as s:
        repo = WorkbenchRepository(s)
        await factory(repo).delivery.reconcile_scripts()
        call = await repo.capability_call(OWNER, cid)
        assert (
            call["status"] == "unknown" and call["detail"]["result"]["stop_requested"]
        )
        assert "artifacts" not in call["detail"]["result"]
        assert (await repo.script_budget_entries(cid))["consume"]["amount"] == Decimal(
            "0.04"
        )
        assert not await repo.pending_metered_scripts()
        rows = await repo.trial_originals(OWNER, call["task_id"])
        assert len(rows) == len(files) == 4
        assert (
            await s.execute(text("select count(sealed) from workbench_program_inbox"))
        ).scalar_one() == 0
    after = await status(db, req, factory)
    charges = after["program_charges"]
    assert Decimal(charges["program"]) == Decimal(after["spent"]) == Decimal("0.04")
    assert Decimal(charges["model"]) == 0
    assert not after["admission"]["receipt"]
    [case] = after["cases"]
    assert (case["status"], case["outcome"]) == (before["status"], before["outcome"])
    actual = final["result"]["received_inputs"]
    for file, row, view in zip(files, rows, case["program_files"], strict=True):
        assert view["cleared_at"] == file["cleared_at"]
        assert view["call_id"] == file["call_id"] == str(row.target.call_id)
        confirmed = failure != "late_wrong_environment" and any(
            f["name"] == file["name"] for f in actual
        )
        assert bool(row.program_received_at) == confirmed
        assert bool(view["program_received_at"]) == confirmed
        if confirmed:
            assert row.cleared_at and row.program_received_at
            assert row.program_received_at > row.cleared_at
    assert (await status(db, req, factory)) == after
    assert charges["pending"] is True
    from test_script_holds_db import Receiver, enable_trial_author

    from app.application.workbench.usage_reporting import deliver
    from app.infrastructure.workbench.usage_outbox import UsageQueue

    await enable_trial_author(db)
    receiver = Receiver()
    assert await deliver(UsageQueue(db), receiver)
    assert receiver.amount is not None
    settled = await status(db, req, factory)
    assert settled == {**after, "program_charges": {**charges, "pending": False}}
    assert len(executor.calls) == 1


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
    selected = req.execution.files_for("program", 1)
    if selected:
        files = subject["program_files"]
        assert {f["call_id"] for f in files} == {str(r.call_id) for r in selected}
        assert {f["name"] for f in files} == {name for name, _ in BATCH}
        assert all(
            not {"account", "device_id", "path", "basis", "data_base64"} & f.keys()
            for f in files
        )
    assert req.draft.source
    assert subject["registered_source"]["digest"] == req.draft.source.digest
    assert subject["registered_source"]["entry"] == req.draft.source.entry
    await approve(db, req, factory, waiting)
    await collect_script(db, factory)
    if runner:
        await runner.wait_drivers(timeout=30)
    await settle(conductor, req)
    report = await status(db, req, factory)
    assert report["status"] == "passed", [
        (row["outcome"], row["detail"], row["assertions"]) for row in report["cases"]
    ]
    [case] = report["cases"]
    if selected:
        assert all(
            f["program_received_at"] and f["cleared_at"] for f in case["program_files"]
        )
        assert [
            {
                k: v
                for k, v in row.items()
                if k not in ("program_received_at", "cleared_at")
            }
            for row in case["program_files"]
        ] == subject["program_files"]
    charges = report["program_charges"]
    assert (Decimal(charges["model"]) > 0) == bool(runner)
    async with db() as session:
        repo = WorkbenchRepository(session)
        [row] = await repo.list_test_cases(str(req.run_id))
        [call] = await repo.capability_calls(OWNER, row["session_id"])
        assert (
            str(call["id"]) == str(action["call_id"]) and call["status"] == "succeeded"
        )
        # Kubelet can report the same second at both ends of a short run.
        # Require a real meter for this call, even when the charged amount is zero.
        entries = await repo.script_budget_entries(str(call["id"]))
        charge = entries["consume"]
        check_script_charge(charge)
        meter = charge["script_evidence"]["meter"]
        assert meter["run_id"] == str(call["id"])
        assert charge["amount"] == Decimal(charges["program"])
        assert (
            entries["reserve"]["amount"]
            == charge["amount"] + entries["release"]["amount"]
        )
        if meter["started_at"] == meter["finished_at"]:
            assert Decimal(charges["program"]) == 0
        else:
            assert Decimal(charges["program"]) > 0
        outputs = await repo.get_test_case_outputs(str(req.run_id), row["case_id"])
        assert outputs == req.execution.suite.cases[0].expected.assertions[0].value
        return case["program_trace"], outputs


@pytest.mark.skipif(
    not os.environ.get("SCRIPT_TEST_PROVISIONER_URL"),
    reason="requires local isolated provisioner",
)
@pytest.mark.parametrize(
    "name", ["dates", "fulfillment", "originals", "cli", "function:fulfillment"]
)
async def test_registered_program_paths(db, name, monkeypatch):
    await admission_setup(db)
    if name != "originals":
        env, sandbox, _ = await seed(db)
        await paths(db, name, env, sandbox)
        return
    second = [
        (name, raw.replace(b"DEMO-12", b"DEMO-22").replace(b"A10", b"A90"))
        for name, raw in PACKS
    ]
    async with listings(db, monkeypatch, BATCH + second) as (svc, source, claims):
        refs = [
            (await inbox.decide(svc, *args, confirm))
            .pin()
            .reference()
            .model_dump(mode="json")
            for args, confirm in claims
        ]
        current = await svc.repo.get_session(claims[0][0][1], owner_actor_id=OWNER)
        await paths(
            db,
            "fulfillment",
            str(current["environment_id"]),
            str(current["sandbox_id"]),
            refs=refs,
            downloads=source,
        )
        assert source.sent == 8


async def paths(db, name, env, sandbox, *, refs=(), downloads=None):
    draft, values, expected, field = example(name)
    if refs:
        values = dict(
            source_mode="originals",
            stock_format="each-v1",
            batch="DEMO-12",
            as_of="2026-12-20",
        )
    executor = SkillExecutor(
        os.environ["SCRIPT_TEST_PROVISIONER_URL"],
        os.environ["SCRIPT_TEST_PROVISIONER_TOKEN"],
    )

    def factory(repo):
        svc = service(repo, operations=file_operations()) if refs else service(repo)
        if downloads:
            svc.browser_executor = downloads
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
        assert draft.program_contract
        entries = draft.program_contract.entries()
        rows = [
            r
            for r in (await svc.formal_sources.sources("author"))["items"]
            if r["kind"] == "registered_script"
        ]
        assert {r["entry"] for r in rows} == set(entries)
        assert len({(r["source"], r["version"], r["digest"]) for r in rows}) == 1
        selected = (
            name
            if draft.program_contract.alternatives
            else draft.program_contract.entrypoint.path
        )
        [source] = [r for r in rows if r["entry"] == selected]
        direct = trial(
            source, draft.program_contract, env, values, expected, files=refs[:4]
        )
        await FormalExecutions(repo, svc).accept(direct, caller="knowlab")

    conductor = KnowbotTestConductor(workbench_stores(db), formal_capabilities=factory)
    first, outputs = await exercise(db, direct, conductor, factory, values)
    assert first["executor"] == "runtime"
    if refs:
        values = {**values, "batch": "DEMO-22", "stock_format": "packs-v2"}
        expected = json.loads(
            json.dumps(expectation(packs=True))
            .replace("DEMO-12", "DEMO-22")
            .replace("A10", "A90")
        )
    req = trial(
        source, draft.program_contract, env, values, expected, field, files=refs[4:]
    )
    fake, runner = ModelServer(), None
    fake.arguments = {field: dict(value=values[field], line=2)}
    await fake.start()
    try:
        conductor, runner = await model_runner(db, fake, req, factory, sandbox)
        second, actual = await exercise(db, req, conductor, factory, values, runner)
        assert second["executor"] == "codex" and second["lines"] == {field: 2}
        if refs:
            assert first["arguments_digest"] != second["arguments_digest"]
            assert actual is not None and outputs is not None
            assert actual == expected and actual != outputs
            assert "stock_format" in second["locked"]
            assert actual["summary"]["stock"]["unit"] == "pack-of-two"
            assert outputs["summary"]["stock"]["unit"] == "piece"
            prompt = str(fake.turn_inputs)
            assert all(ref["call_id"] not in prompt for ref in refs)
            assert "orders.csv" not in prompt and "A900" not in prompt
            assert "packs-v2" not in prompt
        else:
            assert first["arguments_digest"] == second["arguments_digest"]
            assert actual == outputs
        assert len(fake.turn_inputs) == 1 and not fake.failures
    finally:
        if runner:
            await close(runner)
        await fake.close()
