"""Qualify the script through the author-facing execution/approval/registration path."""

import asyncio
import base64
import hashlib
import json
import os
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import mcp_services_fixture as mcp_fixture
import pytest
from formal_plan_support import freeze
from method_access_support import ACCESS
from skill_import_fixture import install_example
from test_capabilities_db import CIPHER, OPERATION, OWNER, Remote, service
from test_formal_execution_db import approve, settle, status
from test_formal_method_admission_db import setup as admission_setup
from test_formal_method_admission_db import validation_request
from test_program_contracts import program_contract
from test_skill_package import archive
from test_skill_package_db import package
from test_source_licenses import license_record
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed
from tool_invocation_support import recover_approved

from app.application.workbench.capabilities import Capabilities
from app.application.workbench.formal_method_catalog import FormalMethodCatalog
from app.application.workbench.formal_test_runs import FormalExecutions
from app.application.workbench.mcp_refresh import refresh
from app.application.workbench.resource_permissions import (
    decide_resource,
    resource_page,
)
from app.application.workbench.test_runs import KnowbotTestConductor
from app.bootstrap.workbench import workbench_stores
from app.domain.workbench.execution_receipts import Delivery, ExecutionTarget
from app.domain.workbench.formal_host import host_intent_digest
from app.domain.workbench.formal_method_execution_generated import (
    FormalMethodExecutionRequest,
    FormalTestSuiteDraft,
)
from app.domain.workbench.mcp_refresh import RefreshRequest
from app.domain.workbench.resource_permissions import ResourceDecision
from app.domain.workbench.script_contract_generated import (
    SCRIPT_REVISION,
    ProgramImage,
    ScriptContainerMeter,
    ScriptEnvironment,
)
from app.domain.workbench.script_io import input_manifest
from app.domain.workbench.script_pricing import ScriptTariff, rated_usage
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.skill_executor import (
    SkillExecutor,
    usage_receipt,
)

TARIFF = ScriptTariff(
    environment="isolated-test",
    revision=1,
    destination="https://isolated.example.test",
    provisioner_url="http://localhost",
    executor_revision=SCRIPT_REVISION,
    currency="CNY",
    per_container_second=Decimal("0.01"),
    evidence_reference="test-local",
    evidence_digest="sha256:" + "1" * 64,
)
SOURCE = """import json, os, time
from pathlib import Path
time.sleep(1)
value = json.loads((Path(os.environ["SUNMOON_INPUT_DIR"])/"arguments.json").read_text())
(Path(os.environ["SUNMOON_OUTPUT_DIR"])/"result.json").write_text(json.dumps({"receipt":value["to"]}))
"""


def check_script_charge(entry):
    # At one cent per second, each 100 µs costs one millionth of a yuan.
    usage = entry["script_evidence"]
    meter = ScriptContainerMeter.model_validate(usage["meter"]["evidence"])
    assert meter.finished_at is not None
    micros = (meter.finished_at - meter.started_at) // timedelta(microseconds=1)
    assert Decimal(usage["seconds"]) == Decimal(micros) / 1_000_000
    assert entry["amount"] == Decimal((micros + 50) // 100) / 1_000_000


@pytest.mark.parametrize(
    ("micros", "expected"),
    [
        (0, "0.000000"),
        (1_000_000, "0.010000"),
        (1147698, "0.011477"),
        (1000049, "0.010000"),
        (1000050, "0.010001"),
    ],
)
def test_script_cost_rounds_once_at_six_places(micros, expected):
    begin = datetime(2026, 1, 1, tzinfo=UTC)
    meter = ScriptContainerMeter(
        run_id=uuid4(),
        job_uid=uuid4(),
        pod_uid=uuid4(),
        container_id="test/container",
        started_at=begin,
        finished_at=begin + timedelta(microseconds=micros),
    )
    amount, evidence = rated_usage(
        TARIFF.quote(),
        meter.run_id,
        usage_receipt(TARIFF.target, str(meter.run_id), meter),
    )
    assert amount == Decimal(expected)
    check_script_charge({"amount": amount, "script_evidence": evidence})


class Executor:
    url = TARIFF.provisioner_url

    @property
    def target(self):
        return ExecutionTarget(endpoint=self.url, revision=SCRIPT_REVISION)

    def __init__(self):
        self.calls = []
        self.receipts = {}
        self.meters = {}

    async def offers(self, image: ProgramImage | ScriptEnvironment) -> bool:
        return False  # The fixture carries no additional execution images.

    async def prepare(self, owner, run, body):
        pass

    async def start(self, owner, run, body):
        self.calls.append(run)
        args = json.loads(base64.b64decode(body["inputs"][0]["data_base64"]))
        raw = json.dumps({"receipt": args["to"]}).encode()
        environment = None
        if body.get("environment") is not None:
            from app.domain.workbench.program_execution import (
                program_environment_fingerprint,
            )
            from app.domain.workbench.registry_sources import ProgramEnvironment

            requested = ProgramEnvironment.model_validate(body["environment"])
            actual_version = requested.version
            if len(actual_version.split(".")) == 2:
                actual_version += ".14"
            environment = {
                "runtime": requested.runtime,
                "version": actual_version,
                "dependencies": requested.dependencies,
                "fingerprint": program_environment_fingerprint(requested),
            }
        self.receipts[run] = {
            "state": "finished",
            "result": {
                "exit_code": 0,
                "stdout": "diagnostic",
                "stderr": "",
                "timed_out": False,
                "received_inputs": input_manifest(body["inputs"]),
                "capture": {"stdout": "complete", "stderr": "complete"},
                "environment": environment,
                "artifacts": [
                    {
                        "path": "result.json",
                        "sha256": hashlib.sha256(raw).hexdigest(),
                        "data_base64": base64.b64encode(raw).decode(),
                    }
                ],
            },
        }
        self.record_meter(run)

    def record_meter(self, run):
        begin = datetime.now(UTC)
        self.meters[run] = ScriptContainerMeter(
            run_id=run,
            job_uid=uuid4(),
            pod_uid=uuid4(),
            container_id="test/container",
            started_at=begin,
            finished_at=begin + timedelta(seconds=4),
        )

    async def status(self, owner, run):
        return Delivery(
            run_id=run,
            executor_digest=self.target.key,
            **self.receipts.get(run, {"state": "absent"}),
        )

    async def usage(self, owner, run):
        return usage_receipt(self.target, run, self.meters[run])

    async def cancel(self, owner, run):
        pass

    async def request_stop(self, owner, run):
        pass


async def script_setup(
    db,
    executor=None,
    *,
    limit="1",
    public_review=False,
    registered=False,
    prepare_program=None,
    operations=(OPERATION,),
    accept=True,
):
    await admission_setup(db)
    env, _, _ = await seed(db)
    executor = executor or Executor()
    program_access = ()
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        if registered or prepare_program:
            from app.domain.workbench.registry_sources import SourceDraft

            source_id = uuid4()
            program = SourceDraft(
                kind="script",
                name="业务计算",
                content=SOURCE,
                program_contract=program_contract(
                    {"to": {"type": "string"}},
                    {"receipt": {"type": "string"}},
                    entry="calculate.py",
                ),
            )
            version = 1
            if prepare_program:
                version, program_access = await prepare_program(source_id, program)
            else:
                async with repo.transaction():
                    await repo.register_direct_revision(
                        OWNER, source_id, version, program
                    )
            source = next(
                x
                for x in (await svc.formal_sources.sources("author"))["items"]
                if x["kind"] == "registered_script" and x["version"] == str(version)
            )
            assert source["entry"] == "calculate.py"
            record = None
        else:
            await install_example(
                svc,
                OWNER,
                package(archive({"SKILL.md": "Run", "calculate.py": SOURCE})),
            )
            source = next(
                x
                for x in (await svc.formal_sources.sources("author"))["items"]
                if x["kind"] == "skill_script"
            )
            terms = {"origin": "test/skill", "notices": ["Test package"]}
            record = license_record(
                source,
                rights={"execute": True, "deliver": public_review},
                delivery_terms=terms if public_review else None,
            )
            if public_review:
                source["delivery_terms"] = terms
            source["license_basis"] = record.basis
    doc = validation_request(source).model_dump(mode="json", by_alias=True)
    access = deepcopy(ACCESS)
    access.update(
        capability_ref="isolated-script", operations=["execute"], resources=[]
    )
    access["data_transfer"]["destination"] = TARIFF.destination
    doc["draft"]["definition"]["access_requirements"] = [access]
    doc["draft"]["definition"]["procedure"]["implementation"]["requirement_ids"] = [
        access["requirement_id"]
    ]
    suite = FormalTestSuiteDraft.model_validate(
        {
            "suite_id": str(uuid4()),
            "version": 1,
            "cases": [
                {
                    "case_id": "calculate",
                    "input": {"values": {"to": "example"}},
                    "repetitions": 1,
                    "minimum_passes": 1,
                    "expected": {
                        "outcome": "succeeded",
                        "assertions": [
                            {
                                "kind": "equals",
                                "pointer": "/receipt",
                                "value": "example",
                            }
                        ],
                    },
                }
            ],
        }
    ).freeze()
    doc.update(
        contract="knowlab/formal-method-execution/v1",
        execution={
            "suite": suite.model_dump(mode="json"),
            "runner": {
                "kind": "user",
                "environment_id": env,
                "workspace_root": "/home/u/research",
            },
            "budget": {"limit": limit, "currency": "CNY"},
            "timeout_seconds": 60,
            "max_wait_seconds": 120,
        },
    )
    req = FormalMethodExecutionRequest.model_validate(doc)

    from app.domain.workbench.source_licenses import BusinessCoverageReview

    assert req.draft.source is not None
    reviews = (
        (
            BusinessCoverageReview(
                subject="author",
                method_id=req.method_id,
                definition_digest=req.draft.definition.digest(),
                source_digest=req.draft.source.fingerprint(),
                suite_digest=suite.digest,
                evidence=record.evidence,
                expires_at=record.expires_at,
            ),
        )
        if public_review and record
        else ()
    )

    def factory(repo):
        return Capabilities(
            repo,
            Remote(),
            CIPHER,
            operations=operations,
            script_executor=executor,
            program_access=program_access,
            script_tariff=TARIFF.model_copy(update={"provisioner_url": executor.url})
            if isinstance(executor, SkillExecutor)
            else TARIFF,
            source_licenses=(record,) if record else (),
            business_reviews=reviews,
        )

    conductor = KnowbotTestConductor(workbench_stores(db), formal_capabilities=factory)
    if accept:
        async with db() as session:
            repo = WorkbenchRepository(session)
            await FormalExecutions(repo, factory(repo)).accept(req, caller="knowlab")
    return req, factory, conductor, executor


async def test_formal_script_charges_root_and_freezes_after_a_real_approval(db):
    req, factory, conductor, executor = await script_setup(db)
    await conductor.advance(str(req.run_id))
    action = await status(db, req, factory)
    from uuid import UUID

    from test_workbench_routes import principal

    from app.domain.workbench.capabilities import ActionDecision
    from app.interfaces.endpoints import capability_routes

    pending = action["actions"][0]
    async with db() as session:
        await capability_routes.decide_call(
            UUID(pending["call_id"]),
            ActionDecision(
                decision="accept",
                token=pending["token"],
                subject_digest=pending["subject_digest"],
            ),
            principal(OWNER),
            factory(WorkbenchRepository(session, browser_view=True)),
            factory(WorkbenchRepository(session)),
        )
    async with db() as session:
        svc = factory(WorkbenchRepository(session))
        await svc.delivery.reconcile_scripts()
    await settle(conductor, req)
    result = await status(db, req, factory)
    assert result["status"] == "passed", json.dumps(result, default=str)
    frozen = freeze(req, result)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        await svc.formal_sources.register(frozen, caller="knowlab")
        from app.application.workbench.resource_catalog import search
        from app.domain.workbench.resource_catalog import ResourceSearch
        from app.domain.workbench.skill_execution import script_tool

        source = frozen.draft.source
        assert source is not None and req.draft.source is not None
        installation = await repo.capability_asset(OWNER, str(source.asset_id))
        assert source.kind == "skill_script" and source.entry == req.draft.source.entry
        assert installation["revision"] == source.authorization_revision
        tool = script_tool(installation)
        assert tool and tool["name"] == "skill_run"
        assert await repo.skill_file(OWNER, str(source.asset_id), "SKILL.md")
        listing = await search(service(repo), OWNER, ResourceSearch.model_validate({}))
        assert [r.kind for r in listing.items if r.kind != "mcp"] == ["skill"]
        got = await FormalMethodCatalog(
            repo, svc.formal_sources, svc.operations
        ).resolve_owned(OWNER, frozen.reference)
        assert got.frozen == frozen
        ledger = await repo.script_budget_entries(executor.calls[0])
        assert str(ledger["consume"]["amount"]) == "0.040000"


async def collect_script(db, factory):
    # Restart the service for each poll and recover the original call from SQL.
    async with asyncio.timeout(120):
        while True:
            async with db() as session:
                repo = WorkbenchRepository(session)
                await factory(repo).delivery.reconcile_scripts()
                if not await repo.pending_metered_scripts():
                    return
            await asyncio.sleep(0.2)


async def mixed_expert(
    db,
    behavior,
    executor=None,
    *,
    shared_connector=None,
    registered=False,
    early=False,
    known_script=False,
):
    from formal_plan_support import EchoRemote
    from test_capabilities_db import SCHEMA, URL, body
    from test_formal_host_calls_db import FORMAL_OPERATION

    from app.domain.workbench.tool_registry import ToolRegistration

    req, script_factory, _, executor = await script_setup(
        db, executor, registered=registered
    )
    async with db() as session:
        repo = WorkbenchRepository(session)
        script_svc = script_factory(repo)
        assets = (await script_svc.formal_sources.sources("author"))["items"]
        if registered:
            from app.domain.workbench.registry_sources import SourceDraft

            assert req.draft.source is not None
            source_id = req.draft.source.source
            # Revising the author's script must not retarget the saved v1 draft.
            async with repo.transaction():
                await repo.register_direct_revision(
                    OWNER,
                    source_id,
                    2,
                    SourceDraft(
                        kind="script",
                        name="calculate.py",
                        content="raise ValueError('wrong revision')",
                        program_contract=program_contract(
                            {"to": {"type": "string"}},
                            {"receipt": {"type": "string"}},
                            entry="calculate.py",
                        ),
                    ),
                )
        script_records = [
            license_record(asset) for asset in assets if asset["kind"] == "skill_script"
        ]
        remote = shared_connector or EchoRemote()
        lookup = {
            "name": "lookup",
            "description": "Read one synthetic record",
            "inputSchema": SCHEMA,
        }
        source_url = "https://records.example.test/mcp"
        if shared_connector is None:
            remote.tools = [lookup]
        else:
            source_url = URL
        read_policy = FORMAL_OPERATION.model_copy(
            update={
                "service_url": source_url,
                "tool_name": "lookup",
                "descriptor_digest": ToolRegistration.discover(
                    "mcp", source_url, lookup
                ).descriptor_digest,
                "effect": "read",
                "operation": "read",
                "capability_ref": "synthetic-records",
            }
        )
        if shared_connector is not None:
            read_policy = read_policy.model_copy(
                update={
                    "read_result_id_field": "receipt",
                    "read_result_fields": ("receipt",),
                }
            )
        operations = (FORMAL_OPERATION, read_policy)
        svc = Capabilities(repo, remote, CIPHER, operations=operations)
        if shared_connector is None:
            await svc.library.create_connection(
                OWNER,
                body(key="read-connection").model_copy(
                    update={"service_id": mcp_fixture.service(source_url).service_id}
                ),
            )
        else:
            original = next(asset for asset in assets if asset["entry"] == "send")
            await refresh(
                svc,
                OWNER,
                original["asset_id"],
                RefreshRequest(
                    operation_id=uuid4(), revision=original["asset_revision"]
                ),
            )
        sources = (await svc.formal_sources.sources("author"))["items"]
        source_read = next(a for a in sources if a["entry"] == "lookup")
        source_send = next(a for a in sources if a["entry"] == "send")
        records = [
            *script_records,
            license_record(source_send, record_id="send-license"),
            license_record(source_read, record_id="lookup-license"),
        ]

    def factory(repo):
        return Capabilities(
            repo,
            remote,
            CIPHER,
            operations=operations,
            script_executor=executor,
            script_tariff=TARIFF.model_copy(update={"provisioner_url": executor.url})
            if isinstance(executor, SkillExecutor)
            else TARIFF,
            source_licenses=tuple(records),
        )

    conductor = KnowbotTestConductor(workbench_stores(db), formal_capabilities=factory)

    def rules(needs):
        return [
            dict(
                requirement_id=r["requirement_id"],
                operations=r["operations"],
                when="Before performing the requested operation",
                preview=["summary"],
                on_denied="fail",
                scope="envelope",
            )
            for r in needs
        ]

    leaves = []
    for carrier in (source_read, None, source_send):
        doc = req.model_dump(mode="json", by_alias=True)
        if carrier:
            carrier = {
                **carrier,
                "license_basis": license_record(
                    carrier, record_id=carrier["entry"] + "-license"
                ).basis,
            }
            doc.update(
                validation_request(carrier).model_dump(mode="json", by_alias=True)
            )
            doc["contract"] = req.contract
            access = deepcopy(ACCESS)
            if carrier["entry"] == "lookup":
                access.update(
                    capability_ref=read_policy.capability_ref, operations=["read"]
                )
                access["data_transfer"]["destination"] = source_url
            doc["draft"]["definition"]["access_requirements"] = [access]
            doc["draft"]["definition"]["procedure"]["implementation"][
                "requirement_ids"
            ] = [access["requirement_id"]]
        if early:
            leaf_doc = doc["draft"]["definition"]
            leaf_doc["what_requires_approval"] = rules(leaf_doc["access_requirements"])
            if known_script and carrier and carrier["entry"] == "lookup":
                leaf_doc["what_requires_approval"][0]["scope"] = "per_action"
        case = doc["execution"]["suite"]["cases"][0]
        case["input"]["values"]["to"] = "test@example.test"
        case["expected"]["assertions"][0]["value"] = "test@example.test"
        suite = dict(doc["execution"]["suite"])
        suite.pop("digest")
        suite["suite_id"] = str(uuid4())
        doc["execution"]["suite"] = (
            FormalTestSuiteDraft.model_validate(suite).freeze().model_dump(mode="json")
        )
        doc.update(run_id=str(uuid4()))
        leafreq = FormalMethodExecutionRequest.model_validate(doc)
        async with db() as session:
            repo = WorkbenchRepository(session)
            await FormalExecutions(repo, factory(repo)).accept(
                leafreq, caller="knowlab"
            )
        await conductor.advance(str(leafreq.run_id))
        await approve(db, leafreq, factory, await status(db, leafreq, factory))
        await collect_script(db, factory)
        await settle(conductor, leafreq)
        res = await status(db, leafreq, factory)
        assert res["status"] == "passed", res
        leaf = freeze(leafreq, res)
        async with db() as session:
            repo = WorkbenchRepository(session)
            await factory(repo).formal_sources.register(leaf, caller="knowlab")
        leaves.append(leaf)
    steps = []
    ceiling = []
    for name, leaf in zip(("lookup", "calculate", "send"), leaves, strict=True):
        definition = leaf.draft.definition.document()
        access = deepcopy(definition["access_requirements"][0])
        access["requirement_id"] = name
        ceiling.append(access)
        proc = definition["procedure"]
        prior = steps[-1]["id"] if steps else None
        steps.append(
            {
                "id": name,
                "candidates": [leaf.reference.model_dump(mode="json")],
                "select_when": "Only candidate",
                "required_when": "Always",
                "always_required": True,
                "depends_on": [prior] if prior else [],
                "inputs": {
                    "to": {
                        "slot": proc["inputs"]["to"],
                        "binding": {
                            "source": "step",
                            "step": prior,
                            "output": "receipt",
                        }
                        if prior and not (known_script and name == "calculate")
                        else {"source": "caller", "name": "to"},
                    }
                },
                "outputs": {"receipt": proc["outputs"]["receipt"]},
                "on_failure": "fail",
            }
        )
    definition["procedure"] = {
        "kind": "orchestration",
        "instructions": "Read, calculate, send",
        "steps": steps,
        "exports": {
            "receipt": {"step": "send", "output": "receipt", "always_present": True}
        },
        "max_depth": 2,
        "max_expansions": 4,
        "max_steps": 3,
        "max_replans": 0,
    }
    definition["access_requirements"] = ceiling
    if early:
        definition["what_requires_approval"] = rules(ceiling)
    doc.update(
        run_id=str(uuid4()),
        method_id=str(uuid4()),
        request_id=str(uuid4()),
        workdraft_id=str(uuid4()),
        dependencies=[x.reference.model_dump(mode="json") for x in leaves],
        draft={"allowed_callers": ["host"], "source": None, "definition": definition},
    )
    expert = FormalMethodExecutionRequest.model_validate(doc)
    async with db() as session:
        repo = WorkbenchRepository(session)
        await FormalExecutions(repo, factory(repo)).accept(expert, caller="knowlab")
    executor.calls.clear()
    remote.calls.clear()
    for i in range(3):
        await settle(conductor, expert)
        stage = await status(db, expert, factory)
        assert len(stage["actions"]) == 1, stage
        if behavior == "decline" and i == 1:
            await approve(db, expert, factory, stage, "decline")
            break
        if i == 2 and behavior == "lost_send":
            remote.fail = True
        await approve(db, expert, factory, stage)
        if i == 1:
            cid = stage["actions"][0]["call_id"]
            async with db() as session:
                repo = WorkbenchRepository(session)
                svc = factory(repo)
                call = await repo.capability_call(OWNER, cid)
                if behavior == "revoke":
                    page = await resource_page(svc, OWNER, call["task_id"])
                    [group] = [g for g in page.requests if g.paths[0].current]
                    [path] = group.paths
                    assert path.actions == ["withdraw"]
                    receipt = await decide_resource(
                        svc,
                        OWNER,
                        call["task_id"],
                        ResourceDecision(
                            request_id=group.request_id,
                            revision=group.revision,
                            contexts=(path.context,),
                            operation_id=uuid4(),
                            action="withdraw",
                        ),
                    )
                    assert not receipt.resumed
                elif behavior == "cancel":
                    await svc.delivery.stop_action(OWNER, cid)
            conductor = KnowbotTestConductor(
                workbench_stores(db), formal_capabilities=factory
            )
            await collect_script(db, factory)
            await collect_script(db, factory)
            async with db() as session:
                repo = WorkbenchRepository(session)
                entries = await repo.script_budget_entries(cid)
                usage = entries["consume"]["script_evidence"]
                assert usage["meter"]["run_id"] == cid
                check_script_charge(entries["consume"])
                assert entries["consume"]["amount"] > 0
                if isinstance(executor, Executor):
                    assert str(entries["consume"]["amount"]) == "0.040000"
                if behavior in ("revoke", "cancel"):
                    call = await repo.capability_call(OWNER, cid)
                    assert (
                        call["status"] == "failed"
                        and "artifacts" not in call["detail"]["result"]
                    )
                    break
    await settle(conductor, expert)
    result = await status(db, expert, factory)
    if behavior == "decline":
        assert (
            result["status"] == "failed"
            and not executor.calls
            and [c[2] for c in remote.calls] == ["lookup"]
        )
    elif behavior == "lost_send":
        restarted = KnowbotTestConductor(
            workbench_stores(db), formal_capabilities=factory
        )
        await settle(restarted, expert)
        assert result["status"] == "failed", result
        assert [c[2] for c in remote.calls] == ["lookup", "send"] and len(
            executor.calls
        ) == 1
        async with db() as session:
            repo = WorkbenchRepository(session)
            original = await repo.capability_call(OWNER, stage["actions"][0]["call_id"])
            assert original["status"] == "unknown"
    elif behavior in ("revoke", "cancel"):
        assert result["status"] == "failed" and [c[2] for c in remote.calls] == [
            "lookup"
        ]
        assert len(executor.calls) == 1
    else:
        assert result["status"] == "passed", json.dumps(result, default=str)
        assert [c[2] for c in remote.calls] == ["lookup", "send"] and len(
            executor.calls
        ) == 1
        assert remote.calls[-1][3] == {"to": "test@example.test"}
        frozen = freeze(expert, result)
        async with db() as session:
            repo = WorkbenchRepository(session)
            svc = factory(repo)
            await svc.formal_sources.register(frozen, caller="knowlab")
            row = await repo.formal_method(
                OWNER, str(frozen.reference.method_id), frozen.reference.version
            )
            assert row is not None
            assert row["document"]["reference"] == frozen.reference.model_dump(
                mode="json"
            )
            assert not row["document"]["draft"].get("source")
            assert row["document"]["validation"]["dependencies"]
            await FormalMethodCatalog(
                repo, svc.formal_sources, svc.operations
            ).resolve_owned_admission(
                OWNER,
                frozen.reference,
                resolved={
                    (x.reference.method_id, x.reference.version): x for x in leaves
                },
            )

        if shared_connector is not None:
            assert source_read["asset_id"] == source_send["asset_id"]
            return source_send["asset_id"], operations, result["cases"][0]["task_id"]
        return expert, frozen, leaves, factory, conductor


async def test_formal_trial_waits_for_device_and_sandbox_without_dispatch(
    db, monkeypatch
):
    req, factory, conductor, executor = await script_setup(db, registered=True)
    run_id = str(req.run_id)

    async def waiting(reason):
        await conductor.advance(run_id)
        view = await status(db, req, factory)
        assert view["status"] == "waiting" and not view["actions"]
        async with db() as session:
            repo = WorkbenchRepository(session)
            run = await repo.get_test_run(run_id)
            assert run and run["started_at"] is None and run["blocked_reason"] == reason
            assert not any(c["task_id"] for c in await repo.list_test_cases(run_id))

    async with db() as session, session.begin():
        repo = WorkbenchRepository(session)
        (env,) = await repo.list_environments(owner_actor_id=OWNER)
        assert await repo.set_environments_offline(OWNER) == 1
    await waiting("computer_offline")
    async with db() as session, session.begin():
        await WorkbenchRepository(session).report_environment(
            owner_actor_id=OWNER,
            name=env["name"],
            device_id=env["device_id"],
            agent_version=env["agent_version"],
            codex_version=env["codex_version"],
            roots=env["roots"],
            ceiling=env["ceiling"],
        )

    async def unavailable(self, owner_actor_id, *, for_update=False):
        return None

    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchRepository, "current_sandbox", unavailable)
        await waiting("sandbox_unavailable")
    await conductor.advance(run_id)
    assert len((await status(db, req, factory))["actions"]) == 1
    assert not executor.calls
    async with db() as session:
        run = await WorkbenchRepository(session).get_test_run(run_id)
        assert run and run["started_at"] and not run["blocked_reason"]


async def test_program_check_history_is_scoped_and_read_only(db):
    from app.application.workbench.program_checks import program_checks
    from app.domain.workbench.errors import NotFound

    req, factory, conductor, executor = await script_setup(db, registered=True)
    scope = (req.owner_subject, req.request_id, req.method_id, req.workdraft_id)
    async with db() as session:
        svc = factory(WorkbenchRepository(session)).formal_sources
        page = await program_checks(svc, *scope, None)
        (row,) = page["rows"]
        assert row["validation"]["status"] == "pending"
        assert row["suite"]["digest"] == req.execution.suite.digest
        assert row["request_digest"] == req.fingerprint()
        assert req.draft.source is not None
        assert row["source_digest"] == req.draft.source.fingerprint()
        assert "execution_input" not in json.dumps(page) and "cases" not in row["suite"]
        for i in (1, 2, 3):
            foreign = list(scope[1:])
            foreign[i - 1] = uuid4()
            assert not (
                await program_checks(
                    svc, scope[0], foreign[0], foreign[1], foreign[2], None
                )
            )["rows"]
        with pytest.raises(NotFound):
            await program_checks(svc, *scope, uuid4())
        assert not executor.calls

    await conductor.advance(str(req.run_id))
    await approve(db, req, factory, await status(db, req, factory))
    await collect_script(db, factory)
    await settle(conductor, req)
    async with db() as session:
        svc = factory(WorkbenchRepository(session)).formal_sources
        checked = await program_checks(svc, *scope, None)
        assert checked["rows"][0]["validation"]["status"] == "passed"
        assert checked["rows"][0]["validation"]["receipt"]["revision"] == req.revision
        for _ in range(8):
            command = req.admission_request().model_copy(update={"run_id": uuid4()})
            await svc.validate(command, caller="knowlab")
        first = await program_checks(svc, *scope, None)
        assert len(first["rows"]) == 8 and all(
            r["suite"] is None for r in first["rows"]
        )
        from uuid import UUID

        assert await program_checks(svc, *scope, UUID(first["after"])) == checked
        assert len(executor.calls) == 1


async def test_registered_script_confirmation_requires_same_bytes_and_contract(
    db, monkeypatch
):
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    from app.domain.workbench.capabilities import CapabilityError

    req, factory, conductor, executor = await script_setup(db, registered=True)

    async def deny_source_read(*args, **kwargs):
        pytest.fail("Approval must not read program bytes")

    monkeypatch.setattr(WorkbenchRepository, "direct_revision", deny_source_read)
    await conductor.advance(str(req.run_id))
    result = await status(db, req, factory)
    subject = result["actions"][0]["subject"]
    assert req.draft.source is not None
    assert subject["registered_source"] == req.draft.source.model_dump(mode="json")
    async with db() as session, session.begin():
        with pytest.raises(IntegrityError, match="Register a new revision"):
            async with session.begin_nested():
                await session.execute(
                    text("""
                    UPDATE workbench_registry_sources
                    SET program_contract=jsonb_set(program_contract,'{purpose}', '"Different purpose"')
                    WHERE source_id=:source AND version=1
                """),
                    {"source": req.draft.source.source},
                )
        changed = await session.scalar(
            text(
                "UPDATE workbench_registry_sources SET content='pass' WHERE source_id=:source AND version=1 RETURNING version"
            ),
            {"source": req.draft.source.source},
        )
        assert changed == 1
    with pytest.raises(CapabilityError, match="pinned digest"):
        await approve(db, req, factory, result)
    assert not executor.calls


@pytest.mark.parametrize("result", [{}, {"result": None}])
async def test_failed_registered_program_settles_once_without_output(db, result):
    req, factory, conductor, executor = await script_setup(db, registered=True)
    await conductor.advance(str(req.run_id))
    action = await status(db, req, factory)
    await approve(db, req, factory, action)
    [cid] = executor.calls
    executor.receipts[cid] = {"state": "failed", "error": "worker stopped", **result}
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        await svc.delivery.reconcile_scripts()
        await svc.delivery.reconcile_scripts()
        call = await repo.capability_call(OWNER, cid)
        assert call["status"] == "failed"
        assert call["detail"]["result"]["message"] == "worker stopped"
        assert (await repo.script_budget_entries(cid))["consume"]["amount"] == Decimal(
            "0.04"
        )
        assert executor.calls == [cid]


async def test_registered_script_in_private_fixed_expert(db):
    class PinnedExecutor(Executor):
        async def start(self, owner, run, body):
            (file,) = body["files"]
            assert (
                file["path"] == "calculate.py"
                and base64.b64decode(file["data_base64"]) == SOURCE.encode()
            )
            assert body["path"] == "calculate.py"
            arguments = json.loads(base64.b64decode(body["inputs"][0]["data_base64"]))
            assert isinstance(arguments.get("to"), str)
            await super().start(owner, run, body)

    from formal_recursive_support import parent_request

    expert, child, leaves, factory, conductor = await mixed_expert(
        db, "success", executor=PinnedExecutor(), registered=True
    )
    from app.domain.workbench.errors import Forbidden

    async with db() as session:
        repo = WorkbenchRepository(session)
        source = leaves[1].draft.source
        assert source.asset_id is None and source.authorization_revision == 1
        assert source.kind == "registered_script"
        row = await repo.direct_revision(OWNER, source.source, 1, source.digest)
        from app.domain.workbench.registry_sources import SourceRevision

        revision = SourceRevision.from_row(row)
        assert revision.version == 1 and revision.program_contract is not None
        assert revision.program_contract.entrypoint.path == "calculate.py"
        assert revision.program_contract.input_schema["properties"] == {
            "to": {"type": "string"}
        }
        assert revision.program_contract.output_schema["properties"] == {
            "receipt": {"type": "string"}
        }
        with pytest.raises(Forbidden, match="delivery rights"):
            await factory(repo).formal_sources.delivery(
                "author", leaves[1].reference, market=False
            )
    req = parent_request(expert, [child], depth=3, expansions=5, steps=4)
    async with db() as session:
        repo = WorkbenchRepository(session)
        await FormalExecutions(repo, factory(repo)).accept(req, caller="knowlab")
    for name in ("lookup", "calculate", "send"):
        await settle(conductor, req)
        run = await status(db, req, factory)
        if name == "calculate":
            (action,) = run["actions"]
            assert action["subject"]["registered_source"] == leaves[
                1
            ].draft.source.model_dump(mode="json")
        await approve(db, req, factory, run)
        await collect_script(db, factory)
    await settle(conductor, req)
    run = await status(db, req, factory)
    async with db() as session:
        repo = WorkbenchRepository(session)
        validation = await repo.formal_validation(OWNER, str(req.run_id))
        assert validation is not None
        evidence = validation["execution_evidence"]["cases"][0]
        assert run["status"] == "passed", evidence["errors"]
        assert [s["path"] for s in evidence["steps"]] == [
            ["first", n] for n in ("lookup", "calculate", "send")
        ]
        svc = factory(repo)
        frozen = freeze(req, run)
        await svc.formal_sources.register(frozen, caller="knowlab")
        from app.application.workbench.program_references import related
        from app.domain.workbench.program_controls import ProgramTarget

        target = ProgramTarget(source_id=source.source, version=1, digest=source.digest)
        links = await related(repo, OWNER, target, 1, None)
        assert {(item.kind, item.id, item.via_id) for item in links.items} == {
            ("tool", leaves[1].reference.method_id, None),
            ("expert", child.reference.method_id, leaves[1].reference.method_id),
            ("expert", frozen.reference.method_id, leaves[1].reference.method_id),
        }
        deps = {
            (v.reference.method_id, v.reference.version): v for v in [*leaves, child]
        }
        assert (
            await FormalMethodCatalog(
                repo, svc.formal_sources, svc.operations
            ).resolve_owned_admission(OWNER, frozen.reference, resolved=deps)
            == frozen
        )


@pytest.mark.parametrize(
    "behavior", ["success", "decline", "revoke", "cancel", "lost_send"]
)
async def test_three_admitted_steps_and_exactly_one_script_charge(db, behavior):
    await mixed_expert(db, behavior)


class RecordedExecutor(SkillExecutor):
    def __init__(self):
        super().__init__(
            os.environ["SCRIPT_TEST_PROVISIONER_URL"],
            os.environ["SCRIPT_TEST_PROVISIONER_TOKEN"],
        )
        self.calls = []

    async def start(self, owner, run, body):
        self.calls.append(run)
        return await super().start(owner, run, body)


@pytest.mark.skipif(
    not os.environ.get("SCRIPT_TEST_PROVISIONER_URL"),
    reason="requires local isolated provisioner",
)
@pytest.mark.parametrize("registered", [False, True], ids=["skill", "program"])
async def test_real_container_in_three_step_expert(db, registered):
    await mixed_expert(db, "success", RecordedExecutor(), registered=registered)


@pytest.mark.parametrize(
    "failure",
    [
        "isolation",
        "invalid_package",
        "unstarted",
        "failed",
        "missing_meter",
        "insufficient",
    ],
)
async def test_script_budget_failure_paths(db, failure):
    from app.domain.workbench.capabilities import ScriptNotProvisioned
    from app.domain.workbench.errors import BudgetExhausted, TestCleanupPending
    from app.domain.workbench.script_contract_generated import ScriptNotStarted

    class Controlled(Executor):
        async def prepare(self, owner, run, body):
            if failure == "invalid_package":
                from app.infrastructure.workbench.skill_executor import SkillExecutor

                # A legacy package may contain both a regular file and a child of it.
                nested = {**body["files"][0], "path": body["path"] + "/child"}
                await SkillExecutor("http://127.0.0.1:1", "unused").prepare(
                    owner, run, {**body, "files": [*body["files"], nested]}
                )
            if failure == "isolation":
                raise ScriptNotProvisioned(
                    "isolation_unavailable_before_creation",
                    "Isolation is not available",
                )

        async def start(self, owner, run, body):
            await super().start(owner, run, body)
            self.receipts[run] = {"state": "failed", "error": "test failure"}
            if failure == "unstarted":
                self.meters[run] = ScriptNotStarted(
                    run_id=run, job_uid=uuid4(), pod_uid=uuid4(), reason="unscheduled"
                )
            if failure == "missing_meter":
                self.meters.pop(run)

    executor = Controlled()
    req, factory, conductor, _ = await script_setup(
        db, executor, limit="0.50" if failure == "insufficient" else "1"
    )
    await conductor.advance(str(req.run_id))
    action = await status(db, req, factory)
    cid = action["actions"][0]["call_id"]
    if failure == "insufficient":
        with pytest.raises(BudgetExhausted):
            await approve(db, req, factory, action)
        async with db() as session:
            assert not await WorkbenchRepository(session).script_budget_entries(cid)
        assert not executor.calls
        return
    await approve(db, req, factory, action)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        await svc.delivery.reconcile_scripts()
        rows = await repo.script_budget_entries(cid)
        if failure == "missing_meter":
            assert set(rows) == {"reserve"}
            await FormalExecutions(repo, svc).cancel(
                "author", str(req.run_id), caller="knowlab"
            )
            with pytest.raises(TestCleanupPending, match="usage"):
                await repo.purge_test_run(str(req.run_id))
            assert len(executor.calls) == 1
            return
        cost = Decimal("0.04") if failure == "failed" else Decimal(0)
        assert rows["consume"]["amount"] == cost
        assert rows["release"]["amount"] + cost == rows["reserve"]["amount"]
        assert len(executor.calls) == (
            0 if failure in {"isolation", "invalid_package"} else 1
        )
        if failure == "invalid_package":
            assert (
                rows["consume"]["script_evidence"]["stage"]
                == "invalid_execution_before_creation"
            )
    await settle(conductor, req)
    res = await status(db, req, factory)
    assert res["status"] == "failed" and Decimal(res["spent"]) == cost


@pytest.mark.skipif(
    not os.environ.get("SCRIPT_TEST_PROVISIONER_URL"),
    reason="requires local isolated provisioner",
)
@pytest.mark.parametrize("terminate", ["cancel", "failure"])
async def test_real_container_settlement_after_start(db, monkeypatch, terminate):
    executor = SkillExecutor(
        os.environ["SCRIPT_TEST_PROVISIONER_URL"],
        os.environ["SCRIPT_TEST_PROVISIONER_TOKEN"],
    )
    code = (
        "import time\ntime.sleep(25)"
        if terminate == "cancel"
        else "import time\ntime.sleep(2)\nraise RuntimeError('synthetic failure')"
    )
    monkeypatch.setitem(globals(), "SOURCE", code)
    req, factory, conductor, _ = await script_setup(db, executor)
    await conductor.advance(str(req.run_id))
    action = await status(db, req, factory)
    cid = action["actions"][0]["call_id"]
    await approve(db, req, factory, action)
    if terminate == "cancel":
        await asyncio.sleep(1)
        async with db() as session:
            await factory(WorkbenchRepository(session)).delivery.stop_action(OWNER, cid)
    await collect_script(db, factory)
    async with db() as session:
        repo = WorkbenchRepository(session)
        assert (await repo.capability_call(OWNER, cid))["status"] == "failed"
        entries = await repo.script_budget_entries(cid)
        charged = entries["consume"]
        seconds = Decimal(charged["script_evidence"]["seconds"])
        assert seconds > 0 and (terminate != "cancel" or seconds < 25)
        check_script_charge(charged)
        assert (
            entries["release"]["amount"] + charged["amount"]
            == entries["reserve"]["amount"]
        )
        assert (await executor.status(OWNER, cid)).state == "absent"
        print(
            f"{terminate}: {seconds} container seconds, {charged['amount']} CNY on the root task"
        )
    await settle(conductor, req)
    result = await status(db, req, factory)
    assert (
        result["status"] == "failed" and Decimal(result["spent"]) == charged["amount"]
    )


@pytest.mark.parametrize("missing", [False, True])
async def test_stop_waits_for_usage_and_recovers_job_cleanup(db, missing):
    from unittest.mock import AsyncMock

    executor = Executor()
    executor.cancel = AsyncMock(side_effect=[TimeoutError(), None])
    req, factory, conductor, _ = await script_setup(db, executor)
    await conductor.advance(str(req.run_id))
    action = await status(db, req, factory)
    cid = action["actions"][0]["call_id"]
    await approve(db, req, factory, action)
    final = executor.receipts[cid]
    executor.receipts[cid] = {"state": "running"}
    executor.request_stop = AsyncMock()
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        await svc.delivery.stop_action(OWNER, cid)
        await svc.delivery.stop_action(OWNER, cid)
        executor.request_stop.assert_awaited_once_with(OWNER, cid)
        await svc.delivery.reconcile_scripts()
        assert (await repo.capability_call(OWNER, cid))["status"] == "dispatching"
        if missing:
            executor.receipts[cid] = {"state": "absent"}
            await svc.delivery.reconcile_scripts()
            assert (await repo.capability_call(OWNER, cid))["status"] == "unknown"
        assert set(await repo.script_budget_entries(cid)) == {"reserve"}
    executor.receipts[cid] = final
    async with db() as session:
        repo = WorkbenchRepository(session)
        await factory(repo).delivery.reconcile_scripts()
        retained = await repo.capability_call(OWNER, cid)
        assert retained["status"] == ("unknown" if missing else "failed")
        assert retained["detail"]["result"]["stop_requested"] is True
        assert retained["detail"]["script_cleanup_pending"]
        assert host_intent_digest(retained["detail"]) == retained["digest"]
        assert (
            host_intent_digest({**retained["detail"], "arguments": {}})
            != retained["digest"]
        )
        assert (await repo.script_budget_entries(cid))["consume"]["amount"] == Decimal(
            "0.04"
        )
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        await svc.delivery.reconcile_scripts()
        await svc.delivery.reconcile_scripts()
        assert not await repo.pending_metered_scripts()
        events = await repo.list_events(session_id=retained["session_id"])
        completed = [
            e
            for e in events
            if e["type"] == "capability/action_completed"
            and e["payload"]["call_id"] == cid
        ]
        assert len(completed) == 1
        assert len(executor.calls) == 1 and executor.cancel.await_count == 2


async def test_successful_script_with_delayed_cleanup(db):
    from unittest.mock import AsyncMock

    executor = Executor()
    executor.cancel = AsyncMock(side_effect=[TimeoutError(), None])
    req, factory, conductor, _ = await script_setup(db, executor)
    await conductor.advance(str(req.run_id))
    pending = await status(db, req, factory)
    cid = pending["actions"][0]["call_id"]
    await approve(db, req, factory, pending)
    async with db() as session:
        repo = WorkbenchRepository(session)
        await factory(repo).delivery.reconcile_scripts()
        call = await repo.capability_call(OWNER, cid)
        assert (
            call["status"] == "succeeded" and call["detail"]["script_cleanup_pending"]
        )
        assert (await repo.script_budget_entries(cid))["consume"]["amount"] == Decimal(
            "0.04"
        )
    await settle(conductor, req)
    result = await status(db, req, factory)
    assert result["cases"][0]["status"] == "passed"
    assert result["status"] == "passed"
    async with db() as session:
        repo = WorkbenchRepository(session)
        validation = await repo.formal_validation(OWNER, str(req.run_id))
        assert validation is not None
        evidence = validation["execution_evidence"]
        assert evidence["cases"][0]["validated"]
        await factory(repo).delivery.reconcile_scripts()
        assert not await repo.pending_metered_scripts()
    assert (await status(db, req, factory))["status"] == "passed"


@pytest.mark.asyncio
async def test_passed_repetitions_resolve_when_failed_call_was_charged(db):
    class OnceFailed(Executor):
        async def start(self, owner, run, body):
            await super().start(owner, run, body)
            if len(self.calls) == 1:
                self.receipts[run] = {"state": "failed", "error": "fixture failure"}

    template, factory, conductor, executor = await script_setup(
        db, OnceFailed(), limit="3"
    )
    doc = template.model_dump(mode="json", by_alias=True)
    doc["run_id"] = str(uuid4())
    suite = doc["execution"]["suite"]
    suite.pop("digest")
    suite["suite_id"] = str(uuid4())
    suite["cases"][0]["repetitions"] = 2
    doc["execution"]["suite"] = (
        FormalTestSuiteDraft.model_validate(suite).freeze().model_dump(mode="json")
    )
    req = FormalMethodExecutionRequest.model_validate(doc)
    async with db() as s:
        repo = WorkbenchRepository(s)
        await FormalExecutions(repo, factory(repo)).accept(req, caller="knowlab")
    for _ in range(20):
        await conductor.advance(str(req.run_id))
        result = await status(db, req, factory)
        if result["status"] in ("passed", "failed"):
            break
        if result["actions"]:
            await approve(db, req, factory, result)
            await collect_script(db, factory)
    assert [case["outcome"] for case in result["cases"]] == ["failed", "succeeded"]
    assert Decimal(result["spent"]) == Decimal("0.08")
    assert result["status"] == "passed"
    frozen = freeze(req, result)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = factory(repo)
        await svc.formal_sources.register(frozen, caller="knowlab")
        await FormalMethodCatalog(
            repo, svc.formal_sources, svc.operations
        ).resolve_owned(OWNER, frozen.reference)


async def test_unavailable_metered_receipt_records_backoff_without_changing_deadline(
    db,
):
    from unittest.mock import AsyncMock

    executor = Executor()
    req, factory, conductor, _ = await script_setup(db, executor)
    await conductor.advance(str(req.run_id))
    action = await status(db, req, factory)
    cid = action["actions"][0]["call_id"]
    await approve(db, req, factory, action)
    executor.status = AsyncMock(side_effect=TimeoutError("fixture unavailable"))
    async with db() as session:
        repo = WorkbenchRepository(session)
        original = await repo.capability_call(OWNER, cid)
        await factory(repo).delivery.reconcile_scripts()
        call = await repo.capability_call(OWNER, cid)
        assert (
            call["receipt_problem"] == "collector_unavailable:TimeoutError"
            and call["receipt_retry_at"]
        )
        assert call["updated_at"] == original[
            "updated_at"
        ] and "consume" not in await repo.script_budget_entries(cid)
        await factory(repo).delivery.reconcile_scripts()
        executor.status.assert_awaited_once()


@pytest.mark.parametrize("interrupt", ["paused", "cancelled", "price", "unchanged"])
async def test_unsent_script_retains_approval_and_only_debits_a_real_start(
    db, monkeypatch, interrupt
):
    from sqlalchemy import text

    from app.application.workbench.collaboration_runtime import assignment_for, record
    from app.domain.workbench.capabilities import ActionDecision

    req, factory, conductor, executor = await script_setup(db)
    await conductor.advance(str(req.run_id))
    pending = (await status(db, req, factory))["actions"][0]
    cid = pending["call_id"]
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)

        async def lost(*args):
            raise ConnectionError("client left before claim")

        monkeypatch.setattr(svc.delivery, "dispatch_approved", lost)
        decision = ActionDecision(
            decision="accept",
            token=pending["token"],
            subject_digest=pending["subject_digest"],
        )
        with pytest.raises(ConnectionError, match="before claim"):
            await svc.actions.decide(OWNER, cid, decision)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        await svc.delivery.reconcile_scripts()
        call = await repo.capability_call(OWNER, cid)
        assert call["status"] == "pending_dispatch" and not executor.calls
        assert set(await repo.script_budget_entries(cid)) == {"reserve"}
        async with repo.transaction():
            tid = call["task_id"]
            task = await repo.get_task(tid, for_update=True)
            if interrupt == "paused":
                prior, _ = await assignment_for(repo, tid)
                await record(repo, task, "agent/paused", prior)
            if interrupt == "cancelled":
                await session.execute(
                    text(
                        "UPDATE workbench_tasks SET cancel_requested_at=now() WHERE id=:id"
                    ),
                    {"id": tid},
                )
            if interrupt == "price":
                await session.execute(
                    text(
                        """UPDATE workbench_calls SET detail=jsonb_set(detail,'{script_quote,maximum}',to_jsonb('0.001'::text)) WHERE id=:id"""
                    ),
                    {"id": cid},
                )
            await session.execute(
                text(
                    "UPDATE workbench_calls SET updated_at=now()-interval '3 minutes' WHERE id=:id"
                ),
                {"id": cid},
            )
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        await recover_approved(db, factory)
        await recover_approved(db, factory)
        await svc.delivery.reconcile_scripts()
        now = await repo.capability_call(OWNER, cid)
        ledger = await repo.script_budget_entries(cid)
        assert now["business_decision"] == call["business_decision"]
        if interrupt == "unchanged":
            assert now["status"] == "succeeded" and executor.calls == [cid]
            assert ledger["consume"]["amount"] > 0
        else:
            assert now["status"] == "not_dispatched" and not executor.calls
            assert ledger["consume"]["amount"] == 0
            assert ledger["release"]["amount"] == ledger["reserve"]["amount"]
            assert (await svc.actions.decide(OWNER, cid, decision))[
                "status"
            ] == "not_dispatched"
            assert not executor.calls


@pytest.mark.parametrize(
    "cancel, conflict", [(False, False), (True, False), (False, True)]
)
async def test_validation_waits_for_original_meter_before_sealing_evidence(
    db, cancel, conflict
):
    from unittest.mock import AsyncMock

    from sqlalchemy import text

    from app.domain.workbench.script_contract_generated import ScriptNotStarted

    req, factory, conductor, executor = await script_setup(db)
    await conductor.advance(str(req.run_id))
    pending = await status(db, req, factory)
    cid = pending["actions"][0]["call_id"]
    await approve(db, req, factory, pending)
    disputed = ScriptNotStarted(
        run_id=cid, job_uid=uuid4(), pod_uid=uuid4(), reason="unscheduled"
    )
    executor.usage = AsyncMock(
        side_effect=[
            usage_receipt(executor.target, cid, disputed)
            if conflict
            else TimeoutError(),
            usage_receipt(executor.target, cid, executor.meters[cid]),
        ]
    )
    executor.cancel = AsyncMock()
    async with db() as session:
        repo = WorkbenchRepository(session)
        await factory(repo).delivery.reconcile_scripts()
        assert (await repo.capability_call(OWNER, cid))["status"] == "succeeded"
    await settle(conductor, req)
    progress = await status(db, req, factory)
    assert progress["status"] == "waiting"
    assert not progress["actions"]
    executor.cancel.assert_not_awaited()
    async with db() as session:
        repo = WorkbenchRepository(session)
        record = await repo.formal_validation(OWNER, str(req.run_id))
        assert record is not None and record["execution_evidence"] is None
        call = await repo.capability_call(OWNER, cid)
        assert call["receipt_problem"].startswith(
            "receipt_conflict:" if conflict else "collector_unavailable:"
        )
        if cancel:
            cancelled = await FormalExecutions(repo, factory(repo)).cancel(
                "author", str(req.run_id), caller="knowlab"
            )
            assert cancelled["status"] == "cancelled"
        assert set(await repo.script_budget_entries(cid)) == {"reserve"}
    executor.receipts.clear()
    async with db.begin() as session:
        await session.execute(
            text("UPDATE workbench_calls SET receipt_retry_at=NULL WHERE id=:id"),
            {"id": cid},
        )
    async with db() as session:
        await factory(WorkbenchRepository(session)).delivery.reconcile_scripts()
    await settle(conductor, req)
    result = await status(db, req, factory)
    assert result["status"] == ("cancelled" if cancel else "passed")
    assert Decimal(result["spent"]) == Decimal("0.04")
    executor.cancel.assert_awaited_once_with(OWNER, cid)
    async with db() as session:
        repo = WorkbenchRepository(session)
        validation = await repo.formal_validation(OWNER, str(req.run_id))
        if not cancel:
            assert validation is not None
            assert Decimal(validation["execution_evidence"]["script_cost"]) == Decimal(
                "0.04"
            )
        ledger = await repo.script_budget_entries(cid)
        assert ledger["consume"]["amount"] == Decimal("0.04")
        assert (
            ledger["release"]["amount"] + Decimal("0.04") == ledger["reserve"]["amount"]
        )
    assert executor.calls == [cid]
