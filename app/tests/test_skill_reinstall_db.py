"""An identical reinstall cannot adopt a prior execution, selection or licence."""

import pytest
from skill_import_fixture import decide_example, install_example
from test_capabilities_db import approval, service
from test_skill_execution_db import Executor, finished_receipt
from test_skill_receipts_worker_db import shipment_package, stage
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db

from app.application.workbench import skill_changes
from app.application.workbench.resource_history import detail, history
from app.domain.workbench.errors import NotFound
from app.domain.workbench.resource_history import UsageFilters
from app.infrastructure.workbench.repository import WorkbenchRepository


async def test_reinstall_does_not_claim_original_script_or_session(db):
    _, _, sid = await seed(db, kind="work")
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        worker = svc.script_executor = Executor()
        original, call = await stage(svc, OWNER, sid)
        old, cid = original["id"], call["id"]
        assert (await svc.actions.decide(OWNER, cid, approval(call)))[
            "status"
        ] == "dispatching"
        worker.receipt = finished_receipt()
        await svc.delivery.reconcile_scripts()
        before = await detail(repo, OWNER, cid)
        await decide_example(svc, OWNER, old, "remove")
        new = await install_example(svc, OWNER, shipment_package())
        assert new["id"] != old
        with pytest.raises(NotFound):
            await skill_changes.preview(svc, OWNER, old, "enable")
        with pytest.raises(NotFound):
            await detail(repo, OTHER, cid)
        choice = await svc.choices.selection(OWNER, sid)
        assert choice["skill_revisions"] == {old: original["revision"]}
        assert {"ref": old, "code": "skill_unavailable"} in choice["issues"]
        after = await detail(repo, OWNER, cid)
        assert str(before.asset_id) == str(after.asset_id) == old
        assert before.status == after.status == "succeeded"
        assert after.current == "withdrawn"
        assert before.name == after.name == "多仓订单履约核对"
        assert before.version == after.version == "3.2"
        assert len(worker.started) == 1
        found = await history(
            repo,
            OWNER,
            UsageFilters.model_validate(
                dict(asset_id=old, version="3.2", term="多仓订单")
            ),
        )
        assert before.skill_read_id == after.skill_read_id and after.skill_read_id
        assert len(found.items) == 2
        assert {str(i.record_id): i.status for i in found.items} == {
            cid: "succeeded",
            str(after.skill_read_id): "used",
        }
        assert all(str(i.asset_id) == old for i in found.items)
        for filters in (
            UsageFilters.model_validate(dict(asset_id=new["id"])),
            UsageFilters.model_validate(dict(asset_id=old, version="1")),
        ):
            assert not (await history(repo, OWNER, filters)).items
