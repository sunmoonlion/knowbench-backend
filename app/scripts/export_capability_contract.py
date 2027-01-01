import argparse
import hashlib
import json
import sys
from pathlib import Path

parser = argparse.ArgumentParser(
    description="Export provider-owned schemas/examples; optionally update the web consumer lock."
)
mode = parser.add_mutually_exclusive_group()
mode.add_argument("--consumer", type=Path)
mode.add_argument(
    "--review",
    action="store_true",
    help="Compare current sources with the checked-in provider bundle without writing files.",
)
args = parser.parse_args()
b = Path(__file__).resolve().parents[1]
f = args.consumer
sys.path.insert(0, str(b))
from app.domain.workbench.capabilities import (  # noqa: E402
    SESSION_TOOL_LIMIT,
    SelectionPut,
    digest,
    tool_key,
)
from app.domain.workbench.capability_contract import (  # noqa: E402
    Asset,
    Call,
    Calls,
    InstallationView,
    PublicOperations,
    Selection,
    SkillImportResult,
)
from app.domain.workbench.formal_method_calls import (  # noqa: E402
    FormalMethodCatalogResponse,
    FormalMethodInvocation,
    FormalMethodInvocations,
)
from app.domain.workbench.program_inbox import (  # noqa: E402
    RETENTION_MINUTES,
    AvailableOriginals,
    OriginalDecision,
    OriginalReceipt,
)
from app.domain.workbench.read_approvals import (  # noqa: E402
    ReadWithdrawal,
)
from app.domain.workbench.registry_sources import ProgramEnvironment  # noqa: E402
from app.domain.workbench.resource_delegation import ResourceDelegation  # noqa: E402
from app.domain.workbench.resource_permissions import (  # noqa: E402
    ResourceDecision,
)
from app.domain.workbench.skill_dependencies import SkillOperations  # noqa: E402
from app.domain.workbench.skill_execution import public_call  # noqa: E402
from app.domain.workbench.skill_programs import SkillPrograms  # noqa: E402
from app.domain.workbench.tool_operations import (  # noqa: E402
    McpOperation,
    OperationCatalog,
    ResourceBinding,
)
from scripts.capability_bundle import bundle, review  # noqa: E402

document = bundle()
if args.review:
    locked = json.loads((b / "contracts/capabilities-v1.json").read_text())
    print(
        "\n".join(review(locked, document))
        or "No capability schema or operation changes."
    )
    sys.exit(0)

(b / "contracts/capabilities-v1.json").write_text(
    json.dumps(
        document,
        ensure_ascii=False,
        indent=2,
    )
    + "\n"
)
ID = "11111111-1111-4111-8111-111111111111"
SID = "22222222-2222-4222-8222-222222222222"
SK = "33333333-3333-4333-8333-333333333333"
CID = "44444444-4444-4444-8444-444444444444"
ACT = "55555555-5555-4555-8555-555555555555"
now = "2026-11-13T00:00:00Z"
key = tool_key(ID, "send")
tool = {
    "name": "send",
    "description": "Send one notice",
    "outputSchema": {"type": "object", "properties": {"receipt": {"type": "string"}}},
    "inputSchema": {
        "type": "object",
        "properties": {"to": {"type": "string"}},
        "required": ["to"],
        "additionalProperties": False,
    },
}
asset = {
    "id": ID,
    "kind": "connection",
    "name": "Office mail",
    "revision": 1,
    "status": "active",
    "detail": {
        "service_id": "a470cd7f-288f-4b56-bea0-14c1e955fabc",
        "service_revision": 1,
        "url": "https://tools.example.test/mcp",
        "account_label": "office@example.test",
        "auth": "bearer",
        "bearer_verified": False,
        "tools": [{**tool, "key": key}],
        "checked_at": now,
    },
    "created_at": now,
    "updated_at": now,
}
instructions = b"Draft and validate a notice before requesting delivery."
skill = {
    "id": SK,
    "kind": "skill",
    "name": "notice",
    "revision": 1,
    "status": "active",
    "detail": {
        "description": "Write a notice",
        "version": "1",
        "files": [
            {
                "path": "SKILL.md",
                "size": len(instructions),
                "sha256": hashlib.sha256(instructions).hexdigest(),
                "media_type": "text/plain",
            }
        ],
        "digest": "b" * 64,
        "tool_requirements": [
            {
                "url": asset["detail"]["url"],
                "name": "send",
                "purpose": "Deliver a notice on request",
                "descriptor_digest": digest(tool),
                "origin": "confirmed",
            }
        ],
        "imported_from": "written",
        "display_name": "notice",
        "format": "instruction-markdown",
    },
    "created_at": now,
    "updated_at": now,
}
listing = {
    "status": "complete",
    "checked_at": now,
    "count": 1,
    "digest": digest([tool]),
}
public_operations = {
    "service_id": asset["detail"]["service_id"],
    "revision": 1,
    "listing": listing,
    "approved_count": 1,
    "agent_count": 1,
    "direct_count": 0,
    "total": 1,
    "offset": 0,
    "items": [
        {
            **tool,
            "descriptor_digest": digest(tool),
            "reviewed": {
                "agent_approved": True,
                "direct_approved": False,
                "effect": "send",
                "operation": "send_mail",
                "version": "1",
            },
        }
    ],
}
installation = {
    "authorization": None,
    "units": {},
    "operation_evidence": {},
    "asset": None,
    "services": [
        {
            "service_id": asset["detail"]["service_id"],
            "revision": 1,
            "name": "Mail",
            "provider": "Office",
            "purpose": "Read mail",
            "public_listing": listing,
            "protocol": "mcp",
            "accounts": [],
            "authentication": ["none", "bearer"],
            "verifies_bearer": False,
            "authorization": None,
        }
    ],
    "requirements": [],
    "runtime_enabled": True,
    "script_execution_enabled": False,
}
selection = {
    "programs": [],
    "session_id": SID,
    "method": None,
    "revision": 1,
    "tools": [key],
    "skills": [SK],
    "skill_revisions": {SK: skill["revision"]},
    "skill_mode": "explicit",
    "purpose": "Notify reader",
    "editable": True,
    "prepared_revision": None,
    "turn": None,
    "preparation": "not_prepared",
    "issues": [],
    "tool_limit": SESSION_TOOL_LIMIT,
    "script_skills": [],
    "operation_accounts": [
        {
            "connection_id": ID,
            "revision": 1,
            "connection_name": asset["name"],
            "account_label": asset["detail"]["account_label"],
            "url": asset["detail"]["url"],
            "paired": None,
            "listing": None,
            "tools": [
                {
                    **tool,
                    "key": key,
                    "effect": "send",
                    "eligibility": "active",
                    "operation_version": "1",
                    "agent_approved": True,
                    "direct_approved": False,
                    "verified_zero_cost": False,
                    "selection_proof": digest([key, "reviewed fixture"]),
                    "resource_fields": [{"role": "recipient", "path": ["to"]}],
                    "attachment_field": None,
                    "descriptor_digest": digest(tool),
                }
            ],
        }
    ],
    "available_skills": [skill],
}
call = {
    "id": CID,
    "owner_actor_id": ACT,
    "session_id": SID,
    "source_asset_id": ID,
    "connection_id": ID,
    "interaction_id": SK,
    "business_decision": {
        "status": "pending",
        "expires_at": "2099-01-01T00:00:00Z",
        "target_state_version": None,
        "options": ["accept", "decline"],
        "choice": None,
        "answer_id": None,
        "decided_at": None,
    },
    "digest": "d" * 64,
    "status": "awaiting_approval",
    "created_at": now,
    "updated_at": now,
    "detail": {
        "connection_id": ID,
        "revision": 1,
        "connection_name": "Office mail",
        "account_label": "office@example.test",
        "purpose": "Notify reader",
        "tool": tool,
        "arguments": {"to": "reader@example.test"},
        "selection_revision": 1,
        "runtime": "e" * 64,
        "approval_token": "synthetic-approval-only",
    },
}
policy = McpOperation(
    service_url=asset["detail"]["url"],
    tool_name=tool["name"],
    descriptor_digest=digest(tool),
    capability_ref="mail",
    version="1",
    operation="send_mail",
    effect="send",
    resources=(ResourceBinding(resource_role="recipient", argument_path=("to",)),),
)
reviewed = SkillOperations(OperationCatalog((policy,)), [asset])
selection["available_skills"] = [
    reviewed.public_asset(skill, programs=SkillPrograms(), selected_tools=[key])
]
call = public_call(call)
examples = {
    m.__name__: m.model_validate(v).model_dump(mode="json", exclude_unset=True)
    for m, v in [
        (Asset, asset),
        (
            SkillImportResult,
            dict(
                skill,
                operation_id=CID,
                classification=dict(
                    operation=CID,
                    revision=1,
                    classification_revision=3,
                    affiliations={"ind_bank": ["spc_loan"]},
                    paths=["Bank / Loans"],
                ),
            ),
        ),
        (InstallationView, installation),
        (PublicOperations, public_operations),
        (Selection, selection),
        (Call, call),
        (Calls, {"calls": [call]}),
    ]
}
lookup = {
    "location": "cloud_browser",
    "site": "https://delivery.example/orders",
    "result_path": "/details",
    "input_label": "订单号",
    "result_label": "签收日期",
    "sends": "order",
    "returns": "received",
    "format": "date",
    "driver": "@playwright/mcp",
    "version": "0.0.88",
    "browser": "149.0.7827.55",
}
examples["BrowserRead"] = Call.model_validate(
    {
        **call,
        "status": "succeeded",
        "business_decision": None,
        "browser_steps": [
            dict(generation=1, step=n, event=event, proof=proof, recorded_at=now)
            for n, event, proof in [
                (0, "claimed", "0" * 64),
                (1, "navigate", "1" * 64),
                (1, "request", None),
                (1, "response", "2" * 64),
                (2, "type", "3" * 64),
                (3, "submit", "4" * 64),
                (3, "request", None),
                (3, "response", "5" * 64),
                (4, "verify", "6" * 64),
                (4, "verified", "6" * 64),
            ]
        ],
        "detail": {
            **call["detail"],
            "account_label": "anonymous",
            "connection_name": "Delivery",
            "tool": {
                "name": "receipt",
                "description": "Look up date",
                "inputSchema": {"type": "object"},
            },
            "purpose": "Check receipt",
            "arguments": {"order": "Q006"},
            "approval": dict(
                browser=lookup,
                verified_zero_cost=True,
                operation="receipt",
                effect="read",
                destination=lookup["site"],
                arguments_digest=digest({"order": "Q006"}),
                resources=[
                    {
                        "resource_kind": "connector",
                        "resource_role": "order",
                        "values": ["Q006"],
                    }
                ],
                attachments=[],
                read_until=None,
                origin=None,
                granted=False,
                revoked=False,
            ),
            "result": {
                "isError": False,
                "structuredContent": {"order": "Q006", "received": "2026-12-04"},
            },
        },
    }
).model_dump(mode="json", exclude_unset=True)
followup = json.loads(json.dumps(examples["BrowserRead"]))
followup["detail"]["view_origin"] = {
    "entry_changed": False,
    "call_id": "1212e82b-129d-48cc-aa7d-a430623f1683",
    "result_label": "实际发货日",
    "verified_at": "2026-11-12T23:59:00Z",
    "valid_until": "2026-11-13T00:04:00Z",
}
examples["BrowserFollowup"] = Call.model_validate(followup).model_dump(
    mode="json", exclude_unset=True
)
listing = json.loads(json.dumps(examples["BrowserRead"]))
view = listing["detail"]
view.update(
    arguments={"order": "DEMO-12"},
    purpose="核对发货明细清单",
    tool=dict(
        name="shipment_listing",
        description="Check the file listing",
        inputSchema={"type": "object"},
    ),
    result=dict(
        isError=False,
        structuredContent=dict(
            order="DEMO-12",
            file=dict(
                name="shipments.csv",
                version="r13",
                bytes=544,
                sha256="c69056675267b8c936480a3123426540ce092daf463bb5a00f032a80c0359f60",
            ),
        ),
    ),
)
view["approval"].update(
    arguments_digest=digest(view["arguments"]),
    operation="shipment_listing",
    browser=dict(
        lookup,
        format=dict(
            kind="file_manifest",
            path="/export",
            version_label="文件版本",
            bytes_label="字节数",
            sha256_label="SHA-256",
        ),
        result_label="发货明细",
        returns="file",
    ),
)
view["approval"]["resources"][0]["values"] = ["DEMO-12"]
examples["BrowserListing"] = Call.model_validate(listing).model_dump(
    mode="json", exclude_unset=True
)
target = dict(
    call_id=listing["id"],
    session_id=listing["session_id"],
    workspace=SK,
    workspace_revision=ACT,
    purpose="personal_program_trial",
    retention_minutes=RETENTION_MINUTES,
    site=lookup["site"],
    path=view["approval"]["browser"]["format"]["path"],
    key=view["arguments"]["order"],
    file=view["result"]["structuredContent"]["file"],
)
examples["OriginalReceipt"] = OriginalReceipt.model_validate(
    dict(target=target, basis=digest(target), status="available")
).model_dump(mode="json")
examples["OriginalDecision"] = OriginalDecision(
    action="download", basis=digest(target)
).model_dump(mode="json")
examples["AvailableOriginals"] = AvailableOriginals.model_validate(
    dict(
        items=[
            dict(target=target, basis=digest(target), expires_at="2026-11-13T00:30:00Z")
        ],
        after=None,
    )
).model_dump(mode="json")
local = json.loads(json.dumps(examples["BrowserRead"]))
local.pop("browser_steps")
local["status"] = "dispatching"
local["detail"]["account_label"] = "Test account"
local["detail"].pop("result")
local_terms = local["detail"]["approval"]
local_terms.pop("browser")
local_terms["local"] = dict(
    location="local_desktop",
    driver="cua-driver",
    version="0.76.8",
    source="Delivery.exe",
    application_version="1.2.3",
    input_label="Order",
    submit_label="Check",
    result_label="Date",
    heading="Delivery",
    format="date",
    sends="order",
    returns="received",
)
local_terms["paired"] = dict(
    location="local_desktop",
    environment_id="aaaaabbb-1111-4111-8111-111111111111",
    device_id="2222abcc-2222-4222-8222-223344556677",
)
local["local_progress"] = dict(
    generation=1,
    revision=2,
    control_revision=1,
    expires=1800000000,
    status="paused",
    control="pause",
    reason="none",
    recorded_at=now,
    events=[dict(stage="claimed", proof="0" * 64)],
)
examples["LocalRead"] = Call.model_validate(local).model_dump(
    mode="json", exclude_unset=True
)
paired_listing = json.loads(json.dumps(listing))
paired_listing.pop("browser_steps")
paired_terms = paired_listing["detail"]["approval"]
paired_listing["detail"]["account_label"] = local["detail"]["account_label"]
labels = paired_terms.pop("browser")["format"]
labels.pop("path")
paired_terms.update(
    paired=local_terms["paired"],
    local=dict(
        local_terms["local"], format=labels, result_label="发货明细", returns="file"
    ),
)
paired_listing["local_progress"] = dict(
    local["local_progress"],
    status="completed",
    control="run",
    revision=15,
    events=[
        dict(stage=step, proof=digest(step))
        for step in (
            "claimed",
            "approved",
            "fill_sent",
            "filled",
            "query_sent",
            "verified",
        )
    ],
)
examples["LocalListing"] = Call.model_validate(paired_listing).model_dump(
    mode="json", exclude_unset=True
)
host = {
    **call,
    "id": "66666666-6666-4666-8666-666666666666",
    "detail": {
        **{
            k: v
            for k, v in call["detail"].items()
            if k not in ("runtime", "selection_revision", "method")
        },
        "execution_kind": "formal_mcp",
    },
}
examples["HostCall"] = Call.model_validate(host).model_dump(
    mode="json", exclude_unset=True
)
examples["Calls"] = Calls.model_validate({"calls": [call, host]}).model_dump(
    mode="json", exclude_unset=True
)
reference = {
    "method_id": "88888888-8888-4888-8888-888888888888",
    "version": 1,
    "digest": "sha256:" + "a" * 64,
}
invocation = {
    "request_id": "99999999-9999-4999-8999-999999999999",
    "method_call_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    "reference": reference,
    "title": "Validated private notice",
    "status": "awaiting_approval",
    "outputs": None,
    "detail": "Awaiting the owner's exact approval; no operation has run.",
}
slot = {
    "description": "Recipient or receipt",
    "schema": {"type": "string"},
    "required": True,
    "meaning": {},
    "on_missing": "fail",
}
formal_item = {
    "reference": reference,
    "title": "Validated private notice",
    "purpose": "Send one confirmed notice",
    "inputs": {"to": slot},
    "outputs": {"receipt": slot},
    "access_requirements": [
        {
            "requirement_id": "deliver-notice",
            "capability_ref": "synthetic-mail",
            "version": "1",
            "operations": ["send"],
            "resources": [
                {
                    "resource_kind": "connector",
                    "resource_role": "recipient",
                    "values": ["reader@example.test"],
                }
            ],
            "data_transfer": {
                "destination": "https://tools.example.test/mcp",
                "argument_fields": ["to"],
                "purpose": "Deliver the confirmed notice",
            },
            "required_when": "always",
            "on_unavailable": "pause",
        }
    ],
    "uncovered": [
        {
            "scenario": "Supplier business effectiveness",
            "reason": "Typed assertions do not prove all supplier behavior",
            "scope": "Private use of the tested method",
        }
    ],
    "available": True,
    "issue": None,
}
for model, value in [
    (
        FormalMethodCatalogResponse,
        {
            "items": [
                formal_item,
                {
                    **formal_item,
                    "reference": {**reference, "version": 2},
                    "available": False,
                    "issue": "Source execution rights are no longer current",
                },
            ]
        },
    ),
]:
    examples[model.__name__] = model.model_validate(value).model_dump(
        mode="json", by_alias=True
    )
probe_call = {
    **call,
    "id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
    "detail": {
        **{k: v for k, v in call["detail"].items() if k != "method"},
        "execution_kind": "formal_probe",
    },
}
examples["FormalProbeCall"] = Call.model_validate(probe_call).model_dump(
    mode="json", exclude_unset=True
)
function_probe = {
    **probe_call,
    "source_asset_id": None,
    "connection_id": None,
    "detail": {
        **probe_call["detail"],
        "source_asset_id": None,
        "connection_id": None,
        "registered_source": {
            "kind": "service_function",
            "source": "knowbase",
            "version": "1",
            "entry": "read_method_input",
            "digest": reference["digest"],
            "license_basis": "author_grant",
            "asset_id": None,
            "asset_revision": None,
        },
        "tool": {
            "name": "read_method_input",
            "description": "Read approved material",
            "inputSchema": {"type": "object"},
        },
        "arguments": {"material_id": ID, "version_no": 1},
        "purpose": "Review an approved report",
        "connection_name": "KnowBase",
        "account_label": "test",
    },
}
examples["RegisteredFunctionProbe"] = Call.model_validate(function_probe).model_dump(
    mode="json", exclude_unset=True
)
material_call = {
    **host,
    "source_asset_id": None,
    "connection_id": None,
    "detail": {
        **host["detail"],
        **{
            k: function_probe["detail"][k]
            for k in (
                "registered_source",
                "tool",
                "arguments",
                "purpose",
                "connection_name",
                "account_label",
                "source_asset_id",
                "connection_id",
            )
        },
        "execution_kind": "formal_function",
        "material_sha256": "a" * 64,
    },
}
examples["OrdinaryMaterialRead"] = Call.model_validate(material_call).model_dump(
    mode="json", exclude_unset=True
)
model_call = {
    **call,
    "id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
    "detail": {
        **{key: value for key, value in call["detail"].items() if key != "method"},
        "execution_kind": "formal_method_model",
        "reference": reference,
        "method_title": "Validated private notice",
    },
}
examples["FormalModelCall"] = Call.model_validate(model_call).model_dump(
    mode="json", exclude_unset=True
)
examples["FormalModelSelection"] = Selection.model_validate(
    {**selection, "formal_methods": [reference]}
).model_dump(mode="json")
examples["FormalModelSelectionPut"] = SelectionPut.model_validate(
    {"revision": 1, "formal_methods": [reference]}
).model_dump(mode="json")
invocation["call"] = model_call
examples["FormalMethodInvocation"] = FormalMethodInvocation.model_validate(
    invocation
).model_dump(mode="json")
examples["FormalMethodInvocations"] = FormalMethodInvocations.model_validate(
    {"calls": [invocation]}
).model_dump(mode="json")
examples["Calls"] = Calls.model_validate(
    {"calls": [call, host, probe_call, model_call]}
).model_dump(mode="json", exclude_unset=True)
authority = ResourceDelegation.model_validate(
    {
        "record_id": "example-resource-review",
        "revision": 1,
        "issuer": "Example resource owner",
        "owner_actor_id": ACT,
        "binding": {
            "kind": "accepted_plan",
            "parent_method_id": "notice-workflow",
            "parent_snapshot_digest": "sha256:" + "b" * 64,
            "child_method_id": "deliver",
            "child_method_version": "1",
        },
        "connection_id": ID,
        "connection_revision": 1,
        "operation_digest": "c" * 64,
        "requirement": formal_item["access_requirements"][0],
        "status": "active",
        "valid_from": now,
        "expires_at": "2026-11-16T00:00:00Z",
        "evidence": {
            "reference": "test-only/resource-review",
            "digest": "sha256:" + "d" * 64,
        },
    }
)
delegation_selection = {
    **selection,
    "skills": [],
    "delegations": {key: authority.reference.model_dump(mode="json")},
    "method": {
        "task_id": CID,
        "profile_id": "notice-workflow",
        "step_id": "deliver_1",
        "declared_tools": [],
        "managed_bindings_supported": True,
        "context": "a" * 64,
        "access_requirements": formal_item["access_requirements"],
        "permission_status": "active",
        "delegation_options": [
            {
                "tool_key": key,
                "authority": authority.reference.model_dump(mode="json"),
                "issuer": authority.issuer,
                "expires_at": authority.expires_at.isoformat(),
                "binding": authority.binding.model_dump(mode="json"),
            }
        ],
    },
}
examples["ResourceDelegationSelection"] = Selection.model_validate(
    delegation_selection
).model_dump(mode="json")
examples["ReadWithdrawal"] = ReadWithdrawal.model_validate(
    {"operation_id": CID, "revision": "c" * 64}
).model_dump(mode="json")
examples["ResourceDecision"] = ResourceDecision.model_validate(
    {
        "request_id": "b" * 64,
        "operation_id": CID,
        "revision": "c" * 64,
        "contexts": ["a" * 64],
        "action": "grant",
        "choice": {
            "tools": [key],
            "delegations": {key: authority.reference.model_dump(mode="json")},
        },
    }
).model_dump(mode="json")
text = json.dumps(examples, ensure_ascii=False, indent=2) + "\n"
(b / "contracts/capabilities-v1.samples.json").write_text(text)
if f is None:
    sys.exit(0)
(f / "tests/fixtures/capabilities-v1.samples.json").write_text(text)
(f / "contracts/provider-locks").mkdir(exist_ok=True)
# Ship only the environment fields to the browser, not the full server schema.
(f / "contracts/provider-locks/program-environment.json").write_text(
    json.dumps(ProgramEnvironment.model_json_schema()["properties"], indent=2) + "\n"
)
for name in ("capabilities-v1.json", "capabilities-v1.samples.json"):
    data = (b / "contracts" / name).read_bytes()
    (f / "contracts/provider-locks" / name).write_bytes(data)
lock = {
    "provider": "knowbench-backend",
    "contract": "capabilities-v1",
    "sha256": hashlib.sha256(
        (b / "contracts/capabilities-v1.json").read_bytes()
    ).hexdigest(),
    "samples_sha256": hashlib.sha256(text.encode()).hexdigest(),
}
(f / "contracts/provider-locks/capabilities-v1.lock.json").write_text(
    json.dumps(lock, indent=2) + "\n"
)
