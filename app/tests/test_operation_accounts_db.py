"""Session lists share the exact connection review without granting access."""

from uuid import uuid4

import pytest
from pydantic import ValidationError
from test_capabilities_db import OPERATION, OWNER, TOOLS, body, service
from test_mcp_refresh_db import Pages, command
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed

from app.application.workbench.mcp_refresh import refresh
from app.application.workbench.operation_labels import correct_private
from app.domain.workbench.capabilities import CapabilityError, SelectionPut, digest
from app.domain.workbench.capability_contract import Selection
from app.domain.workbench.operation_labels import Correction, Wording
from app.domain.workbench.tool_operations import McpOperation
from app.infrastructure.workbench.repository import WorkbenchRepository


async def account_list(db):
    remote = Pages()
    effects = ["read", "write", "send"] * 4
    remote.tools = [
        dict(TOOLS[0], name=f"shipment_{i}", description=f"Shipment record {i}")
        for i in range(14)
    ]
    policies = tuple(
        McpOperation.model_validate(
            dict(
                OPERATION.model_dump(),
                tool_name=tool["name"],
                descriptor_digest=digest(tool),
                operation=tool["name"],
                effect=effect,
            )
        )
        for tool, effect in zip(remote.tools, effects, strict=False)
    )
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=policies)
        project = await svc.library.create_connection(
            OWNER, body().model_copy(update={"account_label": "项目组"})
        )
        for i, tool in enumerate(remote.tools):
            await correct_private(
                svc,
                OWNER,
                project["id"],
                Correction(
                    operation_id=uuid4(),
                    name=tool["name"],
                    descriptor_digest=digest(tool),
                    revision=1,
                    label_revision=0,
                    wording=Wording(
                        title="查询回执" if i == 11 else f"订单操作 {i}",
                        purpose="查签收日期" if i == 11 else f"核对订单 {i}",
                        category="回执" if i >= 11 else "发货",
                    ),
                ),
            )
        remote.tools = [dict(remote.tools[0], description="Read only"), remote.tools[1]]
        private = await svc.library.create_connection(
            OWNER, body("other-contract").model_copy(update={"account_label": "个人"})
        )
        remote.tools = [TOOLS[0], remote.tools[1]]
        prior = await svc.library.create_connection(
            OWNER, body("interrupted").model_copy(update={"account_label": "归档"})
        )
        remote.finish.set()
        remote.fail_page = True
        receipt = await refresh(svc, OWNER, prior["id"], command())
        assert receipt.status == "incomplete"
    return remote, policies, project, private, prior


async def test_manual_lookup_preserves_account_contracts_and_stops_at_discovery(db):
    _, _, sid = await seed(db, kind="chat")
    remote, policies, project, private, prior = await account_list(db)
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=policies)
        initial = await svc.choices.selection(OWNER, sid)
        view = Selection.model_validate(initial)
        assert not view.tools and view.tool_limit == 50
        by_account = {str(a.connection_id): a for a in view.operation_accounts}
        project_tools = by_account[project["id"]].tools
        check = await svc.library.installation(OWNER, "connection", project["id"], 1)
        for tool in project_tools:
            evidence = check["operation_evidence"][tool.key]
            assert evidence["effect"] == tool.effect
            assert evidence["operation_version"] == tool.operation_version
            assert evidence["verified_zero_cost"] == tool.verified_zero_cost
            assert evidence["eligibility"] == tool.eligibility
            assert evidence["label"] == tool.label
            assert evidence["resource_fields"] == [
                r.model_dump() for r in tool.resource_fields
            ]
        assert [t.effect for t in project_tools[:3]] == ["read", "write", "send"]
        label = project_tools[11].label
        assert label and label.wording and label.wording.purpose == "查签收日期"
        assert project_tools[11].effect == "send"
        assert project_tools[12].eligibility == "unverified"
        shadow, exact = by_account[private["id"]].tools
        assert (
            shadow.name == project_tools[0].name
            and shadow.label
            and not shadow.label.wording
        )
        assert shadow.eligibility == "unverified" and shadow.effect is None
        assert not shadow.resource_fields
        assert exact.effect == "write" and exact.eligibility == "active"
        assert exact.resource_fields[0].path == ["to"]
        interrupted = by_account[prior["id"]]
        assert interrupted.listing == "incomplete" and len(interrupted.tools) == 2
        held = interrupted.tools[1]
        assert held.eligibility == "held" and held.effect == "write"
        assert "account-private" not in view.model_dump_json()
        for blocked in (held, shadow):
            assert blocked.selection_proof is None
            with pytest.raises(CapabilityError):
                await svc.choices.save_selection(
                    OWNER,
                    sid,
                    SelectionPut(
                        revision=view.revision, tool_proofs={blocked.key: "0" * 64}
                    ),
                )
        assert await svc.choices.selection(OWNER, sid) == initial
        assert remote.scans == 1 and not remote.calls
        with pytest.raises(ValidationError):
            Selection.model_validate(dict(initial, available_tools=[]))
