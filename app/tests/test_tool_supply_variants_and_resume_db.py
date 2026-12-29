"""End-to-end KnowBench verification for tool input supply variants, cross-account closure authority, interrupt-resume idempotency, and handoff traceability."""

from __future__ import annotations

import base64
import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from formal_plan_support import freeze
from joserfc import jwt
from joserfc.jwk import ECKey
from method_access_support import ACCESS
from pydantic import ValidationError
from skill_import_fixture import install_example
from sqlalchemy import text
from test_capabilities_db import CIPHER, OWNER, Remote, approval
from test_formal_execution_db import approve, settle, status
from test_formal_expert_intake_db import web_app
from test_formal_host_calls_db import FORMAL_OPERATION
from test_formal_method_admission_db import setup as admission_setup
from test_formal_method_admission_db import validation_request
from test_formal_script_execution_db import TARIFF, collect_script
from test_knowbot_test_runs_db import runner_for
from test_program_contracts import program_contract
from test_service_function_sources_db import pin as fn_pin
from test_service_function_sources_db import revision as fn_revision
from test_skill_package import archive
from test_skill_package_db import package
from test_source_licenses import license_record
from test_workbench_ledger_db import OTHER, seed
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal
from test_workbench_task_runtime_db import ScriptedAppServer, close, drive

from app.application.workbench.capabilities import Capabilities
from app.application.workbench.data_function import DataFunction
from app.application.workbench.find_expert import FindExpertService
from app.application.workbench.formal_test_runs import FormalExecutions
from app.application.workbench.knowbase_method_read import TOOL as READ_TOOL
from app.application.workbench.temporary_planning import describe as htn_describe
from app.application.workbench.test_runs import KnowbotTestConductor
from app.application.workbench.tokens import TokenIssuer, generate_private_key_pem
from app.bootstrap.workbench import workbench_stores
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.data_function import descriptor, destination
from app.domain.workbench.execution_receipts import Delivery
from app.domain.workbench.formal_execution import FORMAL_RUNTIME
from app.domain.workbench.formal_method_admission_generated import (
    FormalMethodDraft,
    FrozenFormalMethod,
)
from app.domain.workbench.formal_method_execution_generated import (
    FormalMethodExecutionRequest,
    FormalTestSuiteDraft,
)
from app.domain.workbench.formal_method_generated import MethodRef
from app.domain.workbench.method_search import PlanningQuery
from app.domain.workbench.ordinary_expert import (
    BusinessAction,
    ConsumerMethod,
    ConsumerPlan,
    ExecutionScope,
)
from app.domain.workbench.program_execution import program_environment_fingerprint
from app.domain.workbench.registry_sources import (
    ProgramContract,
    ProgramEnvironment,
    SourceDraft,
)
from app.domain.workbench.script_contract_generated import ScriptContainerMeter
from app.domain.workbench.script_io import input_manifest
from app.domain.workbench.source_licenses import BusinessCoverageReview
from app.domain.workbench.tool_operations import ResourceBinding
from app.domain.workbench.tool_registry import ToolRegistration
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.service_functions import register_revision
from app.infrastructure.workbench.skill_executor import usage_receipt
from app.interfaces.endpoints import capability_routes
from app.interfaces.endpoints.capability_routes import (
    PinnedParentApproval,
    approve_knowbase_read,
)
from app.interfaces.http.middleware.auth import get_web_current_user
from app.interfaces.http.web import workbench_expert as expert_routes

REPORT_BYTES = b"annual-report-2025"
REPORT_SHA = hashlib.sha256(REPORT_BYTES).hexdigest()

STANDARDIZE_SRC = """import json, os
from pathlib import Path
args = json.loads((Path(os.environ["SUNMOON_INPUT_DIR"])/"arguments.json").read_text())
out = {"rows": "standardized:" + args["raw_text"]}
(Path(os.environ["SUNMOON_OUTPUT_DIR"])/"result.json").write_text(json.dumps(out))
"""

Q01_SRC = """import json, os
from pathlib import Path
args = json.loads((Path(os.environ["SUNMOON_INPUT_DIR"])/"arguments.json").read_text())
out = {"roe": "roe_of(" + args["rows"] + ")"}
(Path(os.environ["SUNMOON_OUTPUT_DIR"])/"result.json").write_text(json.dumps(out))
"""


class MultiSubjectDataPeer:
    def __init__(self, issuer: TokenIssuer, material_id: str):
        self.key = ECKey.import_key(issuer.public_pem())
        self.material_id = material_id
        self.grant_id = str(uuid4())
        self.consent_by_token: dict[str, dict] = {}
        self.parent_limits: dict[tuple, datetime] = {}
        self.read_calls: list[tuple[str, dict]] = []

    async def method_receipt(self, token, method_call_id):
        return getattr(self, "receipts", {}).get((token, method_call_id))

    async def approve_method_read(self, token, read, sha256, expires_at):
        assert token in ("author-token", "buyer-token") and sha256 == REPORT_SHA
        key = (token, read["task_id"], read["material_id"], read["version_no"])
        self.consent_by_token[read["path"][-1]["call_id"]] = deepcopy(read)
        leaf = read["path"][-1]["call_id"]
        self.receipts = getattr(self, "receipts", {})
        self.receipts[token, leaf] = {
            "grant_id": self.grant_id,
            "method_call_id": leaf,
            "sha256": sha256,
            "expires_at": min(
                expires_at, self.parent_limits.setdefault(key, expires_at)
            ).isoformat(),
            "read": deepcopy(read),
            "revision": 1,
            "state": "active",
            "revoked_at": None,
            "withdrawal_id": None,
            "preview_id": str(uuid4()),
            "released": 0,
            "in_flight": 0,
        }
        return self.receipts[token, leaf]

    async def revoke_method_read(self, token, grant_id, call_id, withdrawal):
        assert self.receipts[token, call_id]["preview_id"] == withdrawal["preview_id"]
        self.receipts[token, call_id].update(
            state="revoked",
            revoked_at=datetime.now(UTC).isoformat(),
            withdrawal_id=withdrawal["operation_id"],
        )
        self.consent_by_token.pop(call_id, None)

        return self.receipts[token, call_id]

    async def invoke_data_query(self, name, token, body):
        claims = jwt.decode(token, self.key, algorithms=["ES256"]).claims
        assert name == READ_TOOL and claims["aud"] == "knowbase-function"
        call_id = claims["method_read"]["path"][-1]["call_id"]
        assert self.consent_by_token.get(call_id) == claims["method_read"]
        self.read_calls.append((claims["sub"], deepcopy(body["arguments"])))
        return {
            "call_id": body["call_id"],
            "digest": body["digest"],
            "output": {
                "text": REPORT_BYTES.decode(),
                "source": {
                    "version_no": body["arguments"]["version_no"],
                    "material_id": body["arguments"]["material_id"],
                    "sha256": REPORT_SHA,
                    "grant_id": self.grant_id,
                    "method_call_id": call_id,
                },
            },
        }


class SupplyLibrary:
    def __init__(self, material_id: str):
        self.material_id = material_id

    async def preparation_shelf(self, token):
        return [
            {
                "material_id": self.material_id,
                "title": "2025 Annual Report",
                "versions": [{"version_no": 1, "sha256": REPORT_SHA}],
            }
        ]

    async def preparation_material(self, token, mid, numbers):
        if mid != self.material_id:
            return None, set()
        return "2025 Annual Report", {(1, REPORT_SHA)} if 1 in numbers else set()


class SupplyScriptExecutor:
    target = TARIFF.target

    def __init__(self):
        self.calls: list[str] = []
        self.owners: list[str] = []
        self.runs_by_entry: list[str] = []
        self.receipts: dict[str, dict] = {}
        self.meters: dict[str, ScriptContainerMeter] = {}

    async def prepare(self, owner, run, body):
        pass

    async def start(self, owner, run, body):
        self.calls.append(run)
        self.owners.append(owner)
        entry = body["path"]
        self.runs_by_entry.append(entry)
        args = json.loads(base64.b64decode(body["inputs"][0]["data_base64"]))
        if "standardize" in entry:
            payload = {"rows": "standardized:" + args["raw_text"]}
        else:
            payload = {"roe": "roe_of(" + args["rows"] + ")"}
        raw = json.dumps(payload).encode()
        result = {
            "exit_code": 0,
            "stdout": "ok",
            "stderr": "",
            "timed_out": False,
            "received_inputs": input_manifest(body["inputs"]),
            "capture": {"stdout": "complete", "stderr": "complete"},
            "artifacts": [
                {
                    "path": "result.json",
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "data_base64": base64.b64encode(raw).decode(),
                }
            ],
        }
        if body.get("environment"):
            environment = ProgramEnvironment.model_validate(body["environment"])
            result["environment"] = {
                "runtime": environment.runtime,
                "version": "3.13.15",
                "dependencies": environment.dependencies,
                "fingerprint": program_environment_fingerprint(environment),
            }
        self.receipts[run] = {"state": "finished", "result": result}
        begin = datetime.now(UTC)
        self.meters[run] = ScriptContainerMeter(
            run_id=run,
            job_uid=uuid4(),
            pod_uid=uuid4(),
            container_id="test/container",
            started_at=begin,
            finished_at=begin + timedelta(seconds=2),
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


def _str_slot(
    desc: str, *, source_policy: dict | None = None, meaning: dict | None = None
):
    return {
        "description": desc,
        "schema": {"type": "string"},
        "required": True,
        "meaning": meaning or {},
        "on_missing": "pause",
        **({"source_policy": source_policy} if source_policy else {}),
    }


def _suite(case_id: str, values: dict, pointer: str, expected_val: str):
    return (
        FormalTestSuiteDraft.model_validate(
            {
                "suite_id": str(uuid4()),
                "version": 1,
                "cases": [
                    {
                        "case_id": case_id,
                        "input": {"values": values},
                        "repetitions": 1,
                        "minimum_passes": 1,
                        "expected": {
                            "outcome": "succeeded",
                            "assertions": [
                                {
                                    "kind": "equals",
                                    "pointer": pointer,
                                    "value": expected_val,
                                }
                            ],
                        },
                    }
                ],
            }
        )
        .freeze()
        .model_dump(mode="json")
    )


async def _author_token():
    return "author-token"


async def _buyer_token():
    return "buyer-token"


async def _build_supply_ecosystem(db):
    await admission_setup(db, licensed=True)
    author_env, _, _ = await seed(db, owner=OWNER, root="/home/u/research/author")
    await seed(db, owner=OTHER, root="/home/u/research/buyer")

    material_id = str(uuid4())
    issuer = TokenIssuer(generate_private_key_pem(), issuer="knowbench")
    peer = MultiSubjectDataPeer(issuer, material_id)
    reader = DataFunction(peer, issuer)
    executor = SupplyScriptExecutor()
    remote = Remote()

    rev = fn_revision(
        name=READ_TOOL,
        required_permissions=["method.inputs.read"],
        scenes=["incubation", "step"],
        input_schema={
            "type": "object",
            "properties": {
                "material_id": {"type": "string"},
                "version_no": {"type": "integer"},
            },
            "required": ["material_id", "version_no"],
            "additionalProperties": False,
        },
    )
    read_url = destination(READ_TOOL)
    read_reg = ToolRegistration.discover("service_function", read_url, descriptor(rev))
    async with db() as s:
        await register_revision(s, rev)

    read_op = FORMAL_OPERATION.model_copy(
        update={
            "service_url": read_url,
            "tool_name": READ_TOOL,
            "descriptor_digest": read_reg.descriptor_digest,
            "operation": READ_TOOL,
            "effect": "read",
            "capability_ref": "knowbase",
            "resources": (
                ResourceBinding(
                    resource_role="material", argument_path=("material_id",)
                ),
            ),
        }
    )
    operations = (FORMAL_OPERATION, read_op)
    read_license = license_record(fn_pin(rev), record_id="author-knowbase-read")

    skill_zip = archive({"SKILL.md": "Compute ROE", "q01.py": Q01_SRC})
    async with db() as s:
        repo = WorkbenchRepository(s)
        base_svc = Capabilities(
            repo,
            remote,
            CIPHER,
            operations=operations,
            script_executor=executor,
            script_tariff=TARIFF,
            source_licenses=(read_license,),
            data_function=reader,
        )
        # Seller A registers private standardize.py AND packaged public skill q01.py.
        std_source_id = uuid4()
        async with repo.transaction():
            await repo.register_direct_revision(
                OWNER,
                std_source_id,
                1,
                SourceDraft(
                    kind="script",
                    name="standardize.py",
                    content=STANDARDIZE_SRC,
                    program_contract=ProgramContract.model_validate(
                        program_contract(
                            {"raw_text": {"type": "string"}},
                            {"rows": {"type": "string"}},
                            entry="standardize.py",
                        )
                    ),
                ),
            )
        await install_example(base_svc, OWNER, package(skill_zip))
        # Buyer B installs the acquired runtime skill package for Q01 (no author sources!).
        await install_example(base_svc, OTHER, package(skill_zip))
        author_sources = (await base_svc.formal_sources.sources("author"))["items"]
        buyer_sources = (await base_svc.formal_sources.sources("other"))["items"]

    src_read = next(x for x in author_sources if x["kind"] == "service_function")
    src_std = next(x for x in author_sources if x["kind"] == "registered_script")
    src_q01_raw = next(x for x in author_sources if x["kind"] == "skill_script")
    buyer_q01_raw = next(x for x in buyer_sources if x["kind"] == "skill_script")

    terms = {"origin": "luna/q01-skill", "notices": ["Financial tool package"]}
    q01_author_lic = license_record(
        src_q01_raw,
        record_id="author-q01-skill",
        subject="author",
        rights={"execute": True, "deliver": True},
        delivery_terms=terms,
    )
    q01_buyer_lic = license_record(
        buyer_q01_raw,
        record_id="buyer-q01-skill",
        subject="other",
        rights={"execute": True, "deliver": False},
    )
    src_q01 = {
        **src_q01_raw,
        "delivery_terms": terms,
        "license_basis": q01_author_lic.basis,
    }

    reviews: list[BusinessCoverageReview] = []

    def factory(repo):
        return Capabilities(
            repo,
            remote,
            CIPHER,
            operations=operations,
            script_executor=executor,
            script_tariff=TARIFF,
            source_licenses=(read_license, q01_author_lic, q01_buyer_lic),
            business_reviews=tuple(reviews),
            data_function=reader,
            runtime_url="http://testserver/api/mcp/capabilities",
        )

    conductor = KnowbotTestConductor(workbench_stores(db), formal_capabilities=factory)
    runner_spec = {
        "kind": "user",
        "environment_id": author_env,
        "workspace_root": "/home/u/research",
    }

    # 1. Qualify & register private `read_doc` (service_function: knowbase/read_method_input)
    read_doc_req_raw = validation_request(src_read).model_dump(
        mode="json", by_alias=True
    )
    rdef = read_doc_req_raw["draft"]["definition"]
    rdef["capability_declaration"]["title"] = "读取财报原文"
    rdef["procedure"]["inputs"] = {
        "material_id": _str_slot("Material ID", meaning={"source": "knowbase"}),
        "version_no": {**_str_slot("Version"), "schema": {"type": "integer"}},
    }
    rdef["procedure"]["outputs"] = {
        "text": _str_slot("Raw text"),
        "source": {**_str_slot("Source receipt"), "schema": {"type": "object"}},
    }
    rdef["procedure"]["implementation"]["requirement_ids"] = ["kb_read"]
    rdef["how_to_validate"][0]["outputs"] = ["text", "source"]
    rdef["access_requirements"] = [
        {
            "requirement_id": "kb_read",
            "capability_ref": "knowbase",
            "version": read_op.version,
            "operations": [READ_TOOL],
            "resources": [
                {
                    "resource_kind": "connector",
                    "resource_role": "material",
                    "values": [material_id],
                }
            ],
            "data_transfer": {
                "destination": read_url,
                "argument_fields": ["material_id", "version_no"],
                "purpose": "Read financial report from KnowBase",
            },
            "required_when": "always",
            "on_unavailable": "pause",
        }
    ]
    read_doc_req_raw.update(
        contract=FORMAL_RUNTIME,
        execution={
            "runner": runner_spec,
            "budget": {"limit": "2", "currency": "CNY"},
            "timeout_seconds": 60,
            "max_wait_seconds": 120,
            "suite": _suite(
                "read",
                {"material_id": material_id, "version_no": 1},
                "/text",
                REPORT_BYTES.decode(),
            ),
        },
    )
    read_req = FormalMethodExecutionRequest.model_validate(read_doc_req_raw)
    async with db() as s:
        repo = WorkbenchRepository(s)
        await FormalExecutions(repo, factory(repo)).accept(read_req, caller="knowlab")
    await conductor.advance(str(read_req.run_id))
    st = await status(db, read_req, factory)
    act = st["actions"][0]
    async with db() as s:
        svc = factory(WorkbenchRepository(s))
        await approve_knowbase_read(
            UUID(act["call_id"]),
            PinnedParentApproval(
                subject_digest=act["subject_digest"],
                sha256=REPORT_SHA,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            ),
            principal(OWNER),
            _author_token,
            svc,
        )
    await approve(db, read_req, factory, st)
    await settle(conductor, read_req)
    read_res = await status(db, read_req, factory)
    assert read_res["status"] == "passed", read_res
    read_frozen = freeze(read_req, read_res)
    async with db() as s:
        await factory(WorkbenchRepository(s)).formal_sources.register(
            read_frozen, caller="knowlab"
        )

    # 2. Qualify & register private `standardize_rows` (registered_script)
    script_access = deepcopy(ACCESS)
    script_access.update(
        capability_ref="isolated-script",
        operations=["execute"],
        resources=[],
    )
    script_access["data_transfer"]["destination"] = TARIFF.destination

    std_raw = validation_request(src_std).model_dump(mode="json", by_alias=True)
    sdef = std_raw["draft"]["definition"]
    sdef["capability_declaration"]["title"] = "财报行标准化"
    std_acc = deepcopy(script_access)
    std_acc["requirement_id"] = "std_exec"
    std_acc["data_transfer"]["argument_fields"] = ["raw_text"]
    sdef["access_requirements"] = [std_acc]
    sdef["procedure"]["implementation"]["requirement_ids"] = ["std_exec"]
    sdef["procedure"]["inputs"] = {"raw_text": _str_slot("Raw report text")}
    sdef["procedure"]["outputs"] = {"rows": _str_slot("Standardized financial rows")}
    sdef["how_to_validate"][0]["outputs"] = ["rows"]
    std_raw.update(
        contract=FORMAL_RUNTIME,
        execution={
            "runner": runner_spec,
            "budget": {"limit": "2", "currency": "CNY"},
            "timeout_seconds": 60,
            "max_wait_seconds": 120,
            "suite": _suite(
                "std",
                {"raw_text": "annual-report-2025"},
                "/rows",
                "standardized:annual-report-2025",
            ),
        },
    )
    std_req = FormalMethodExecutionRequest.model_validate(std_raw)
    async with db() as s:
        repo = WorkbenchRepository(s)
        await FormalExecutions(repo, factory(repo)).accept(std_req, caller="knowlab")
    await conductor.advance(str(std_req.run_id))
    await approve(db, std_req, factory, await status(db, std_req, factory))
    await collect_script(db, factory)
    await settle(conductor, std_req)
    std_res = await status(db, std_req, factory)
    assert std_res["status"] == "passed", std_res
    std_frozen = freeze(std_req, std_res)
    async with db() as s:
        await factory(WorkbenchRepository(s)).formal_sources.register(
            std_frozen, caller="knowlab"
        )

    # 3. Qualify & register public `Q01` (skill_script with pinned_material_lineage)
    q01_raw = validation_request(src_q01).model_dump(mode="json", by_alias=True)
    qdef = q01_raw["draft"]["definition"]
    qdef["capability_declaration"].update(
        title="Q01 净资产收益率核算",
        purpose="根据标准化财务报表行计算净资产收益率 ROE",
        applies_when=["已具备标准化财务报表行"],
        promises={"roe_ready": "输出经核验的 ROE 指标"},
    )
    q01_acc = deepcopy(script_access)
    q01_acc["requirement_id"] = "q01_exec"
    q01_acc["data_transfer"]["argument_fields"] = ["rows"]
    qdef["access_requirements"] = [q01_acc]
    qdef["procedure"]["implementation"]["requirement_ids"] = ["q01_exec"]
    qdef["procedure"]["inputs"] = {
        "rows": _str_slot(
            "Standardized financial rows",
            source_policy={
                "mode": "pinned_material_lineage",
                "allowed_method_ids": [str(std_frozen.reference.method_id)],
            },
        )
    }
    qdef["procedure"]["outputs"] = {"roe": _str_slot("Computed ROE")}
    qdef["how_to_validate"] = [
        {
            "promise_id": "roe_ready",
            "outputs": ["roe"],
            "check": "Check ROE value",
            "evidence": "Script output",
            "on_failure": "fail",
        }
    ]
    q01_suite = _suite(
        "q01",
        {"rows": "standardized:annual-report-2025"},
        "/roe",
        "roe_of(standardized:annual-report-2025)",
    )
    q01_raw.update(
        contract=FORMAL_RUNTIME,
        execution={
            "runner": runner_spec,
            "budget": {"limit": "2", "currency": "CNY"},
            "timeout_seconds": 60,
            "max_wait_seconds": 120,
            "suite": q01_suite,
        },
    )
    q01_req = FormalMethodExecutionRequest.model_validate(q01_raw)
    assert q01_req.draft.source is not None
    reviews.append(
        BusinessCoverageReview(
            subject="author",
            method_id=q01_req.method_id,
            definition_digest=q01_req.draft.definition.digest(),
            source_digest=q01_req.draft.source.fingerprint(),
            suite_digest=q01_req.execution.suite.digest,
            evidence=q01_author_lic.evidence,
            expires_at=q01_author_lic.expires_at,
        )
    )
    async with db() as s:
        repo = WorkbenchRepository(s)
        await FormalExecutions(repo, factory(repo)).accept(q01_req, caller="knowlab")
    await conductor.advance(str(q01_req.run_id))
    await approve(db, q01_req, factory, await status(db, q01_req, factory))
    await collect_script(db, factory)
    await settle(conductor, q01_req)
    q01_res = await status(db, q01_req, factory)
    assert q01_res["status"] == "passed", q01_res
    q01_frozen = FrozenFormalMethod.model_validate(
        {
            **freeze(q01_req, q01_res).model_dump(mode="json", by_alias=True),
            "visibility": "public",
        }
    )
    async with db() as s:
        await factory(WorkbenchRepository(s)).formal_sources.register(
            q01_frozen, caller="knowlab"
        )

    # 4. Qualify & register public `V_supply` variant ([read_doc -> standardize_rows -> Q01])
    v_def = {
        "contract": "knowlab/formal-method/v1",
        "capability_declaration": {
            "title": "Q01 净资产收益率核算",
            "purpose": "根据标准化财务报表行计算净资产收益率 ROE",
            "applies_when": [
                "仅提供 KnowBase 原始财报资料，需自动读取并标准化后核算 ROE"
            ],
            "excludes": [],
            "promises": {"roe_ready": "输出经核验的 ROE 指标"},
        },
        "access_requirements": [
            deepcopy(rdef["access_requirements"][0]),
            deepcopy(std_acc),
            deepcopy(q01_acc),
        ],
        "procedure": {
            "kind": "orchestration",
            "instructions": "Read KnowBase report, standardize rows, and run Q01",
            "steps": [
                {
                    "id": "supply_1_read",
                    "candidates": [read_frozen.reference.model_dump(mode="json")],
                    "select_when": "Pinned KnowBase reader",
                    "required_when": "Always",
                    "always_required": True,
                    "depends_on": [],
                    "inputs": {
                        "material_id": {
                            "slot": _str_slot(
                                "Report material", meaning={"source": "knowbase"}
                            ),
                            "binding": {"source": "caller", "name": "report_material"},
                        },
                        "version_no": {
                            "slot": {
                                **_str_slot("Version"),
                                "schema": {"type": "integer"},
                            },
                            "binding": {"source": "caller", "name": "version_no"},
                        },
                    },
                    "outputs": rdef["procedure"]["outputs"],
                    "on_failure": "fail",
                },
                {
                    "id": "supply_2_std",
                    "candidates": [std_frozen.reference.model_dump(mode="json")],
                    "select_when": "Pinned standardizer",
                    "required_when": "Always",
                    "always_required": True,
                    "depends_on": ["supply_1_read"],
                    "inputs": {
                        "raw_text": {
                            "slot": _str_slot("Raw report text"),
                            "binding": {
                                "source": "step",
                                "step": "supply_1_read",
                                "output": "text",
                            },
                        }
                    },
                    "outputs": sdef["procedure"]["outputs"],
                    "on_failure": "fail",
                },
                {
                    "id": "target_tool",
                    "candidates": [q01_frozen.reference.model_dump(mode="json")],
                    "select_when": "Pinned Q01",
                    "required_when": "Always",
                    "always_required": True,
                    "depends_on": ["supply_2_std"],
                    "inputs": {
                        "rows": {
                            "slot": qdef["procedure"]["inputs"]["rows"],
                            "binding": {
                                "source": "step",
                                "step": "supply_2_std",
                                "output": "rows",
                            },
                        }
                    },
                    "outputs": qdef["procedure"]["outputs"],
                    "on_failure": "fail",
                },
            ],
            "exports": {
                "roe": {"step": "target_tool", "output": "roe", "always_present": True}
            },
            "max_depth": 3,
            "max_expansions": 6,
            "max_steps": 4,
            "max_replans": 0,
        },
        "how_to_validate": qdef["how_to_validate"],
        "what_requires_approval": [],
    }
    v_meta = {
        "variant_of": q01_frozen.reference.model_dump(mode="json"),
        "variant_kind": "supply",
        "label": "从知识库自动取数",
        "supply_recipe": {
            "supply_steps": [
                {
                    "step_id": "supply_1_read",
                    "provider": read_frozen.reference.model_dump(mode="json"),
                    "inputs": {
                        "material_id": {
                            "source": "caller",
                            "name": "report_material",
                        },
                        "version_no": {
                            "source": "caller",
                            "name": "version_no",
                        },
                    },
                },
                {
                    "step_id": "supply_2_std",
                    "provider": std_frozen.reference.model_dump(mode="json"),
                    "inputs": {
                        "raw_text": {
                            "source": "step",
                            "step": "supply_1_read",
                            "output": "text",
                        }
                    },
                },
            ],
            "slot_map": {"rows": {"step_id": "supply_2_std", "output": "rows"}},
        },
    }
    v_suite = _suite(
        "v_supply",
        {"report_material": material_id, "version_no": 1},
        "/roe",
        "roe_of(standardized:annual-report-2025)",
    )
    v_req = FormalMethodExecutionRequest.model_validate(
        {
            "contract": FORMAL_RUNTIME,
            "run_id": str(uuid4()),
            "owner_subject": "author",
            "request_id": str(uuid4()),
            "workdraft_id": str(uuid4()),
            "revision": 1,
            "method_id": str(uuid4()),
            "dependencies": [
                read_frozen.reference.model_dump(mode="json"),
                std_frozen.reference.model_dump(mode="json"),
                q01_frozen.reference.model_dump(mode="json"),
            ],
            "draft": {
                "source": None,
                "allowed_callers": ["host"],
                "definition": v_def,
                "variant": v_meta,
            },
            "execution": {
                "runner": runner_spec,
                "budget": {"limit": "4", "currency": "CNY"},
                "timeout_seconds": 60,
                "max_wait_seconds": 120,
                "suite": v_suite,
            },
        }
    )
    reviews.append(
        BusinessCoverageReview(
            subject="author",
            method_id=v_req.method_id,
            definition_digest=v_req.draft.definition.digest(),
            source_digest=None,
            suite_digest=v_req.execution.suite.digest,
            evidence=q01_author_lic.evidence,
            expires_at=q01_author_lic.expires_at,
        )
    )
    async with db() as s:
        repo = WorkbenchRepository(s)
        await FormalExecutions(repo, factory(repo)).accept(v_req, caller="knowlab")
    # Drive all 3 steps of V_supply's author qualification test
    await settle(conductor, v_req)
    st0 = await status(db, v_req, factory)
    act0 = st0["actions"][0]
    async with db() as s:
        svc = factory(WorkbenchRepository(s))
        await approve_knowbase_read(
            UUID(act0["call_id"]),
            PinnedParentApproval(
                subject_digest=act0["subject_digest"],
                sha256=REPORT_SHA,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            ),
            principal(OWNER),
            _author_token,
            svc,
        )
    await approve(db, v_req, factory, st0)
    for _ in range(2):
        await settle(conductor, v_req)
        stage = await status(db, v_req, factory)
        await approve(db, v_req, factory, stage)
        await collect_script(db, factory)
    await settle(conductor, v_req)
    v_res = await status(db, v_req, factory)
    assert v_res["status"] == "passed", v_res
    v_frozen = FrozenFormalMethod.model_validate(
        {
            **freeze(v_req, v_res).model_dump(mode="json", by_alias=True),
            "visibility": "public",
        }
    )
    async with db() as s:
        await factory(WorkbenchRepository(s)).formal_sources.register(
            v_frozen, caller="knowlab"
        )

    peer.read_calls.clear()
    executor.calls.clear()
    executor.owners.clear()
    executor.runs_by_entry.clear()

    return SimpleNamespace(
        factory=factory,
        peer=peer,
        executor=executor,
        library=SupplyLibrary(material_id),
        material_id=material_id,
        read_frozen=read_frozen,
        std_frozen=std_frozen,
        q01_frozen=q01_frozen,
        v_frozen=v_frozen,
    )


async def test_slot_source_policy_enforced_in_consumer_plan(db):
    eco = await _build_supply_ecosystem(db)
    q01_def = eco.q01_frozen.draft.definition
    bypass_orch = {
        "contract": "knowlab/formal-method/v1",
        "capability_declaration": q01_def.capability_declaration.model_dump(
            mode="json"
        ),
        "access_requirements": [
            r.model_dump(mode="json") for r in q01_def.access_requirements
        ],
        "procedure": {
            "kind": "orchestration",
            "instructions": "Attempt raw caller bypass into constrained Q01",
            "steps": [
                {
                    "id": "raw_q01",
                    "candidates": [eco.q01_frozen.reference.model_dump(mode="json")],
                    "select_when": "Only candidate",
                    "required_when": "Always",
                    "always_required": True,
                    "depends_on": [],
                    "inputs": {
                        "rows": {
                            "slot": _str_slot("Unverified manual rows"),
                            "binding": {"source": "caller", "name": "rows"},
                        }
                    },
                    "outputs": {
                        k: v.model_dump(mode="json", by_alias=True)
                        for k, v in q01_def.procedure.outputs.items()
                    },
                    "on_failure": "fail",
                }
            ],
            "exports": {
                "roe": {"step": "raw_q01", "output": "roe", "always_present": True}
            },
            "max_depth": 2,
            "max_expansions": 3,
            "max_steps": 2,
            "max_replans": 0,
        },
        "how_to_validate": [r.model_dump(mode="json") for r in q01_def.how_to_validate],
        "what_requires_approval": [],
    }
    # Layer 1: stripping source_policy on a CallerValue is caught by compile_method.
    root_draft = FormalMethodDraft.model_validate(
        {"definition": bypass_orch, "source": None, "allowed_callers": ["host"]}
    )
    with pytest.raises(ValidationError, match="SlotSourcePolicy"):
        ConsumerPlan(
            temporary=True,
            match_task_id=uuid4(),
            preparation_revision=1,
            preview_digest="sha256:" + "a" * 64,
            resources={"raw_q01": ExecutionScope(scope_id="sha256:" + "3" * 64)},
            reference=MethodRef(
                method_id=uuid4(),
                version=1,
                digest=root_draft.definition.digest(),
            ),
            draft=root_draft,
            arguments={"rows": "forged manual rows"},
            dependencies=(
                ConsumerMethod(
                    reference=eco.q01_frozen.reference,
                    draft=eco.q01_frozen.draft,
                ),
            ),
            business_actions={
                "raw_q01": BusinessAction(
                    action_id="sha256:" + "1" * 64,
                    scope_id="sha256:" + "2" * 64,
                    operation="execute",
                    effect="execute",
                    reason="per_action",
                )
            },
            policies={"raw_q01": "sha256:" + "b" * 64},
        )

    # Layer 2: even if the outer wrapper preserves source_policy on its root slot,
    # ConsumerPlan.verify_plan (reject_root_constrained_inputs=True) blocks manual caller input!
    preserved_orch = deepcopy(bypass_orch)
    preserved_orch["procedure"]["steps"][0]["inputs"]["rows"]["slot"] = (
        q01_def.procedure.inputs["rows"].model_dump(mode="json", by_alias=True)
    )
    preserved_draft = FormalMethodDraft.model_validate(
        {"definition": preserved_orch, "source": None, "allowed_callers": ["host"]}
    )
    with pytest.raises(ValidationError, match="pinned_material_lineage"):
        ConsumerPlan(
            temporary=True,
            match_task_id=uuid4(),
            preparation_revision=1,
            preview_digest="sha256:" + "a" * 64,
            resources={"raw_q01": ExecutionScope(scope_id="sha256:" + "3" * 64)},
            reference=MethodRef(
                method_id=uuid4(),
                version=1,
                digest=preserved_draft.definition.digest(),
            ),
            draft=preserved_draft,
            arguments={"rows": "forged manual rows"},
            dependencies=(
                ConsumerMethod(
                    reference=eco.q01_frozen.reference,
                    draft=eco.q01_frozen.draft,
                ),
            ),
            business_actions={
                "raw_q01": BusinessAction(
                    action_id="sha256:" + "1" * 64,
                    scope_id="sha256:" + "2" * 64,
                    operation="execute",
                    effect="execute",
                    reason="per_action",
                )
            },
            policies={"raw_q01": "sha256:" + "b" * 64},
        )


async def test_cross_account_buyer_executes_supply_variant_with_interrupt_resume_and_handoff(
    db, monkeypatch
):
    eco = await _build_supply_ecosystem(db)

    # 1. Verify KnowBench delivery payload includes co-listed variants & intake_modes,
    #    and nested orchestration referencing a variant is rejected at admission.
    async with db() as s:
        repo = WorkbenchRepository(s)
        fm = eco.factory(repo).formal_sources
        parent_delivery = await fm.delivery(
            "author",
            eco.q01_frozen.reference,
            market=True,
            include_kind=True,
        )
        assert parent_delivery["method_kind"] == "tool"
        assert len(parent_delivery["variants"]) == 1
        assert parent_delivery["variants"][0][
            "reference"
        ] == eco.v_frozen.reference.model_dump(mode="json")
        assert (
            parent_delivery["public_contract"]["intake_modes"][0]["variant_kind"]
            == "supply"
        )

        from app.domain.workbench.formal_method_admission_generated import (
            CONTRACT as ADMISSION_CONTRACT,
        )
        from app.domain.workbench.formal_method_admission_generated import (
            FormalMethodValidationRequest,
        )

        nested_bad_req = FormalMethodValidationRequest.model_validate(
            {
                "contract": ADMISSION_CONTRACT,
                "run_id": str(uuid4()),
                "owner_subject": "author",
                "request_id": str(uuid4()),
                "workdraft_id": str(uuid4()),
                "revision": 1,
                "method_id": str(uuid4()),
                "dependencies": [eco.v_frozen.reference.model_dump(mode="json")],
                "draft": {
                    "source": None,
                    "allowed_callers": ["host"],
                    "definition": {
                        **eco.v_frozen.draft.definition.document(),
                        "procedure": {
                            "kind": "orchestration",
                            "instructions": "Attempt to nest variant",
                            "steps": [
                                {
                                    "id": "bad_step",
                                    "candidates": [
                                        eco.v_frozen.reference.model_dump(mode="json")
                                    ],
                                    "select_when": "Always",
                                    "required_when": "Always",
                                    "always_required": True,
                                    "depends_on": [],
                                    "inputs": {
                                        "report_material": {
                                            "slot": _str_slot("Material"),
                                            "binding": {
                                                "source": "caller",
                                                "name": "report_material",
                                            },
                                        },
                                        "version_no": {
                                            "slot": {
                                                **_str_slot("Version"),
                                                "schema": {"type": "integer"},
                                            },
                                            "binding": {
                                                "source": "caller",
                                                "name": "version_no",
                                            },
                                        },
                                    },
                                    "outputs": {"roe": _str_slot("ROE")},
                                    "on_failure": "fail",
                                }
                            ],
                            "exports": {
                                "roe": {
                                    "step": "bad_step",
                                    "output": "roe",
                                    "always_present": True,
                                }
                            },
                            "max_depth": 4,
                            "max_expansions": 10,
                            "max_steps": 6,
                            "max_replans": 0,
                        },
                    },
                },
            }
        )
        with pytest.raises(CapabilityError, match="orchestration step"):
            await fm.validate(nested_bad_req, caller="knowlab")

    # 2. Buyer B (`OTHER`, subject="other") holds market rights ONLY on Q01 + V_supply
    #    (NOT on Seller A's private `read_doc` or `standardize_rows`!).
    buyer_qualified = {eco.q01_frozen.reference, eco.v_frozen.reference}

    class BuyerMarket:
        async def planning_window(self, subject, offset, limit):
            assert subject == "other"
            ordered = [eco.q01_frozen.reference, eco.v_frozen.reference]
            return ordered[offset : offset + limit], False

        async def planning_formal_refs(self, subject, refs):
            assert subject == "other"
            return buyer_qualified.intersection(
                MethodRef.model_validate(r) for r in refs
            )

    handoff_submissions: list[dict] = []

    class FakeIncubations:
        async def submit(self, request: dict):
            handoff_submissions.append(deepcopy(request))
            return {
                "handoff": "author_revision",
                "request_id": str(uuid4()),
                "studio_method_id": str(eco.q01_frozen.reference.method_id),
                "next_version": 2,
            }

    def buyer_factory(repo):
        caps = eco.factory(repo)
        caps.formal_sources.market = BuyerMarket()
        return caps

    # Verify Buyer B directory vs composition vs HTN describe rules
    async with db() as s:
        reg = buyer_factory(WorkbenchRepository(s)).formal_sources.registry
        dir_page = await reg.planning_versions(
            OTHER, 20, 0, query=PlanningQuery(stage="directory")
        )
        assert [str(x["method_id"]) for x in dir_page["items"]] == [
            str(eco.q01_frozen.reference.method_id)
        ]
        assert dir_page["items"][0]["intake_modes"] == [
            {
                "variant_kind": "supply",
                "label": "从知识库自动取数",
                "reference": eco.v_frozen.reference.model_dump(mode="json"),
                "public_inputs": ["report_material", "version_no"],
            }
        ]
        comp_page = await reg.planning_versions(
            OTHER,
            20,
            0,
            query=PlanningQuery(stage="composition", question="计算 ROE"),
        )
        assert all(
            str(x["method_id"]) != str(eco.v_frozen.reference.method_id)
            for x in comp_page["items"]
        )
        described = await htn_describe(reg, OTHER, [eco.q01_frozen.reference])
        assert described[0]["preferred_upstream_ids"] == [
            str(eco.read_frozen.reference.method_id),
            str(eco.std_frozen.reference.method_id),
        ]

    # 3. Buyer B selects V_supply in FIND_EXPERT, binds Buyer B's MaterialPin,
    #    executes Step 0 (KnowBase read) + Step 1 (Seller A's private standardize.py),
    #    interrupts & restarts runner, and resumes Step 2 (Q01) without re-fetching!
    v_ref = eco.v_frozen.reference.model_dump(mode="json")
    proposal = {
        "contract": "knowbench/expert-match/v5",
        "requirements": [
            {
                "id": "r1",
                "kind": "result",
                "statement": "Calculate ROE from KnowBase report",
                "question_quote": "ROE",
                "required": True,
            }
        ],
        "outcome": "candidates",
        "picks": [
            {
                "reference": v_ref,
                "reason": "Matches raw KnowBase report intake",
                "coverage": [
                    {
                        "requirement": "r1",
                        "promise": "roe_ready",
                        "quote": "输出经核验的 ROE 指标",
                    }
                ],
                "limitations": [],
            }
        ],
        "explanation": "Matched supply variant",
        "clarification": None,
    }
    model = ScriptedAppServer([json.dumps(proposal), json.dumps(proposal)])
    await model.start()
    runner = runner_for(db)
    runner.capabilities = buyer_factory
    try:
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                await s.execute(
                    text(
                        "UPDATE workbench_sandboxes SET app_server_url=:url, token_ref='inline:t' "
                        "WHERE owner_actor_id=:owner"
                    ),
                    {"url": f"ws://127.0.0.1:{model.port}", "owner": OTHER},
                )
                buyer_env = await s.scalar(
                    text(
                        "SELECT id FROM workbench_environments WHERE owner_actor_id=:owner LIMIT 1"
                    ),
                    {"owner": OTHER},
                )
                project = await repo.create_project(
                    owner_actor_id=OTHER,
                    environment_id=str(buyer_env),
                    workspace_root="/home/u/research",
                    path="buyer-roe",
                    title="Buyer ROE",
                )

        app = web_app(db, None, monkeypatch)
        app.dependency_overrides[get_web_current_user] = lambda: principal(
            OTHER
        ).model_copy(update={"subject": "other"})

        def finder(session):
            repo = WorkbenchRepository(session, browser_view=True)
            caps = buyer_factory(repo)
            return FindExpertService(
                repo,
                formal_registry=caps.formal_sources.registry,
                incubations=FakeIncubations(),
                planning_owners=frozenset({"other"}),
                material_read_enabled=True,
                script_enabled=True,
                instruction_service=None,
            )

        monkeypatch.setattr(expert_routes, "find_expert_service", finder)

        async def buyer_service():
            async with db() as s:
                yield buyer_factory(WorkbenchRepository(s, browser_view=True))

        app.dependency_overrides[capability_routes.service] = buyer_service
        app.dependency_overrides[capability_routes.method_read_service] = buyer_service
        app.dependency_overrides[expert_routes.get_web_knowbase_token_provider] = (
            lambda: _buyer_token
        )
        monkeypatch.setattr(expert_routes, "knowbase_v2", lambda: eco.library)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.post(
                f"/api/workbench/projects/{project}/find-expert",
                json={
                    "reference": v_ref,
                    "question": "请根据我的 2025 年报计算 ROE",
                    "idempotency_key": "buyer-supply-run",
                    "match_budget": {"limit": "2", "currency": "CNY"},
                    "match_contract": "knowbench/expert-match/v5",
                },
            )
            assert resp.status_code == 201, resp.text
            match_id = resp.json()["task_id"]
            path = f"/api/workbench/find-expert/{match_id}"
            await drive(runner)
            matched = (await client.get(path)).json()
            review_digest = matched["formal"]["review_digest"]
            assert (
                await client.put(
                    path + "/selection",
                    json={"reference": v_ref, "review_digest": review_digest},
                )
            ).status_code == 200

            pin = {
                "material_id": eco.material_id,
                "version_no": 1,
                "sha256": REPORT_SHA,
            }
            prep_body = {
                "expected_revision": 0,
                "review_digest": review_digest,
                "model_choices": {},
                "budget_limit": "2.00",
                "values": {},
                "materials": {"report_material": pin},
                "accounts": {},
            }
            assert (
                await client.put(path + "/preparation", json=prep_body)
            ).status_code == 200
            preview = (await client.get(path + "/execution-preview?revision=1")).json()
            assert not preview["dispatch_gap"] and not preview["issues"], preview
            assert [s["path"] for s in preview["steps"]] == [
                ["supply_1_read"],
                ["supply_2_std"],
                ["target_tool"],
            ]

            exec_resp = await client.put(
                path + "/execution",
                json={
                    "revision": 1,
                    "resources": [
                        {"scope_id": s["resource_id"]} for s in preview["steps"]
                    ],
                    "preview_digest": preview["preview_digest"],
                },
            )
            assert exec_resp.status_code == 200, exec_resp.text
            task_id = exec_resp.json()["task_id"]

            # Step 0: KnowBase material read (Buyer B's material & consent!)
            await drive(runner)
            async with db() as s:
                repo = WorkbenchRepository(s)
                att0 = (await repo.list_attempts(task_id))[-1]
                call0 = await repo.capability_call(
                    OTHER, att0["refs"]["capability_call_id"]
                )
            assert call0["status"] == "awaiting_approval"
            kb_url = f"/api/workbench/capability-calls/{call0['id']}/knowbase-read"
            kb_req = (await client.get(kb_url)).json()
            assert (
                await client.post(
                    kb_url,
                    json={
                        "subject_digest": kb_req["subject_digest"],
                        "expires_at": kb_req["expires_at"],
                        "sha256": REPORT_SHA,
                    },
                )
            ).status_code == 200
            assert (
                await client.post(
                    f"/api/workbench/capability-calls/{call0['id']}/decision",
                    json=approval(call0).model_dump(mode="json"),
                )
            ).status_code == 200
            assert eco.peer.read_calls == [
                ("other", {"material_id": eco.material_id, "version_no": 1})
            ]

            # Step 1: Seller A's private `standardize.py` executed in Buyer B's container!
            await drive(runner)
            async with db() as s:
                repo = WorkbenchRepository(s)
                att1 = (await repo.list_attempts(task_id))[-1]
                call1 = await repo.capability_call(
                    OTHER, att1["refs"]["capability_call_id"]
                )
            assert call1["status"] == "awaiting_approval"
            assert (
                await client.post(
                    f"/api/workbench/capability-calls/{call1['id']}/decision",
                    json=approval(call1).model_dump(mode="json"),
                )
            ).status_code == 200
            await collect_script(db, buyer_factory)

            # Drive once so Step 1 finishes and Step 2 (`target_tool`: Q01) opens its call,
            # THEN shut down the runner mid-flight to prove interrupt & resume idempotency!
            await drive(runner)
            async with db() as s:
                repo = WorkbenchRepository(s)
                mid_task = await repo.get_task(task_id)
                assert int(mid_task["current_step"]) == 2
                att2 = (await repo.list_attempts(task_id))[-1]
                call2 = await repo.capability_call(
                    OTHER, att2["refs"]["capability_call_id"]
                )
                assert call2["status"] == "awaiting_approval"

            await runner._shutdown()
            runner = runner_for(db)
            runner.capabilities = buyer_factory
            await drive(runner)

            # Still exactly 1 KnowBase read and 1 standardization script run after restart!
            assert len(eco.peer.read_calls) == 1
            assert eco.executor.runs_by_entry == ["standardize.py"]

            assert (
                await client.post(
                    f"/api/workbench/capability-calls/{call2['id']}/decision",
                    json=approval(call2).model_dump(mode="json"),
                )
            ).status_code == 200
            await collect_script(db, buyer_factory)
            await drive(runner)

            finished = (await client.get(path)).json()
            assert finished["execution_state"] == "SUCCEEDED", finished
            assert finished["delivery"] == {
                "roe": "roe_of(standardized:annual-report-2025)"
            }
            assert len(eco.peer.read_calls) == 1
            assert eco.executor.runs_by_entry == ["standardize.py", "q01.py"]
            assert eco.executor.owners == [OTHER, OTHER]

            # 4. Verify formal_handoff on a selected variant rewrites reference -> Q01
            resp2 = await client.post(
                f"/api/workbench/projects/{project}/find-expert",
                json={
                    "reference": v_ref,
                    "question": "请补充扣非 ROE 口径",
                    "idempotency_key": "buyer-supply-handoff",
                    "match_budget": {"limit": "2", "currency": "CNY"},
                    "match_contract": "knowbench/expert-match/v5",
                },
            )
            assert resp2.status_code == 201, resp2.text
            match2 = resp2.json()["task_id"]
            path2 = f"/api/workbench/find-expert/{match2}"
            await drive(runner)
            matched2 = (await client.get(path2)).json()
            rd2 = matched2["formal"]["review_digest"]
            assert (
                await client.put(
                    path2 + "/selection",
                    json={"reference": v_ref, "review_digest": rd2},
                )
            ).status_code == 200
            handoff_resp = await client.put(
                path2 + "/handoff",
                json={
                    "review_digest": rd2,
                    "reference": v_ref,
                    "gap": "需要同时支持扣非净资产收益率口径",
                },
            )
            assert handoff_resp.status_code == 200, handoff_resp.text
            hbody = handoff_resp.json()
            assert hbody["mode"] == "author_revision"
            assert hbody["studio_method_id"] == str(eco.q01_frozen.reference.method_id)
            assert hbody["next_version"] == 2
            assert len(handoff_submissions) == 1
            sent = handoff_submissions[0]
            assert sent["contract"] == "knowlab/formal-handoff/v2"
            assert sent["reference"] == eco.q01_frozen.reference.model_dump(mode="json")
            assert sent["gap"].startswith(
                f"[触发入口形态: 从知识库自动取数 ({eco.v_frozen.reference.method_id}@v1)]\n"
            )
    finally:
        await close(runner)
        await model.close()
