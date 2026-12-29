"""Collect the original worker receipt when stop and completion overlap."""

import asyncio
import base64
import json
import os

import pytest
from examples.fulfillment.prepare import arguments
from selection_fixture import prepare_package_script
from skill_import_fixture import Example, decide_example, install_example
from test_capabilities_db import approval, service
from test_formal_script_execution_db import RecordedExecutor
from test_fulfillment_example import ROOT, document
from test_skill_package import archive
from test_skill_package_db import token
from test_workbench_ledger_db import OWNER, seed
from test_workbench_ledger_db import db as db
from tool_invocation_support import request_call

from app.domain.workbench.capabilities import SelectionPut, tool_key
from app.domain.workbench.skill_installation import ArchiveInput
from app.infrastructure.workbench.repository import WorkbenchRepository


def shipment_package(*, wait=False):
    # Keep the center program intact. Supply all four synthetic exports as its arguments.
    wrapper = """import os, runpy
os.environ["SUNMOON_INPUT_DIR"] = os.getcwd()
runpy.run_path("fulfillment.py", run_name="__main__")
"""
    files = {
        "SKILL.md": "核对订单、库存、发货签收和退货清单。交付差异与原件索引。",
        "arguments.json": json.dumps(arguments()),
        "fulfillment.py": (ROOT / "fulfillment.py").read_bytes(),
        "reconcile.py": ("import time; time.sleep(20)\n" if wait else "") + wrapper,
    }
    return Example(
        source=ArchiveInput(kind="zip", archive_base64=archive(files)),
        name="多仓订单履约核对",
        description="多仓履约核对",
        version="3.2",
    )


async def stage(svc, owner, sid, *, wait=False):
    asset = await install_example(svc, owner, shipment_package(wait=wait))
    view = await svc.choices.selection(owner, sid)
    await svc.choices.save_selection(
        owner,
        sid,
        SelectionPut(
            revision=view["revision"], skill_revisions={asset["id"]: asset["revision"]}
        ),
    )
    prepared = await prepare_package_script(svc, owner, sid, asset)
    staged = await request_call(
        svc,
        sid,
        token(prepared),
        tool_key(asset["id"], "skill_run"),
        {"path": "reconcile.py"},
    )
    return asset, await svc.repo.capability_call(owner, staged["call_id"])


@pytest.mark.skipif(
    not os.environ.get("SCRIPT_TEST_PROVISIONER_URL"), reason="requires isolated worker"
)
@pytest.mark.parametrize("action", ["stop", "disable", "remove", "running"])
async def test_worker_receipt_survives_stop_until_recorded(db, action):
    _, _, sid = await seed(db, kind="work")
    executor = RecordedExecutor()
    async with db() as session:
        svc = service(WorkbenchRepository(session))
        svc.script_executor = executor
        asset, call = await stage(svc, OWNER, sid, wait=action == "running")
        cid = call["id"]
        assert (await svc.actions.decide(OWNER, cid, approval(call)))[
            "status"
        ] == "dispatching"
        if action != "running":
            async with asyncio.timeout(25):
                while True:
                    receipt = await executor.status(OWNER, cid)
                    if receipt.state != "running":
                        break
                    await asyncio.sleep(0.15)
            assert receipt.state == "finished"
        if action in ("stop", "running"):
            pending = await svc.delivery.cancel_script(OWNER, cid)
            assert (
                pending["status"] == "dispatching"
                and pending["detail"]["result"]["stop_requested"]
            )
        else:
            await decide_example(svc, OWNER, asset["id"], action)
        assert (await executor.status(OWNER, cid)).state != "absent"
        async with asyncio.timeout(50):
            while True:
                await svc.delivery.reconcile_scripts()
                saved = await svc.repo.capability_call(OWNER, cid)
                if saved["status"] != "dispatching":
                    break
                await asyncio.sleep(0.25)
        result = saved["detail"]["result"]
        if action == "running":
            assert saved["status"] == "failed" and result["stop_requested"]
        else:
            assert saved["status"] == "succeeded"
            [artifact] = result["artifacts"]
            assert artifact["path"] == "result.json"
            assert json.loads(base64.b64decode(artifact["data_base64"])) == document(
                "expected"
            )
        assert (await executor.status(OWNER, cid)).state == "absent"
        assert list(map(str, executor.calls)) == [str(cid)]
