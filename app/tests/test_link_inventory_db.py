"""Method center asks the paired computer only, never the active window."""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from environment_fixture import simulate_presence
from sqlalchemy import text
from test_workbench_agent_service import A, B, paired_environment, use
from test_workbench_ledger_db import db as db
from test_workbench_routes import make_client as make_client

from app.domain.workbench import link_inventory as ui
from scripts.export_link_inventory import generate


def test_published_contract_and_link_consumer_are_current():
    app = Path(__file__).resolve().parents[1]
    consumer = app.parents[2] / "sunmoon-link/agent"
    for path, value in generate(consumer).items():
        if path.is_relative_to(app) or consumer.exists():
            assert path.read_text() == value
    sample = json.loads((app / "contracts/link-ui/v1/sample.json").read_text())
    assert ui.inspect_receipt(
        ui.Inspection.model_validate(sample["request"]), sample["report"]
    )["browser"]


def report(params) -> dict[str, Any]:
    return dict(
        **params,
        status="inspected",
        readback="scalar-and-manifest/v1",
        transfer="picked-original/v1",
        driver="cua-driver",
        version=ui.DRIVER,
        mcp=ui.MCP,
        binary=ui.FILES["cua-driver.exe"],
        tools=list(ui.TOOLS),
    )


def test_only_an_isolated_browser_can_qualify():
    req = ui.inspect_request(str(uuid4()), uuid4())
    assert ui.PREPARE == {"allow_launch": True, "profile": {"mode": "isolated_new"}}
    for missing in ui.BROWSER:
        raw = report(req.model_dump())
        raw["tools"].remove(missing)
        result = ui.inspect_receipt(req, raw)
        assert result["desktop"] and not result["browser"]


def test_two_surfaces_are_independent_and_driver_output_never_reaches_the_web():
    req = ui.inspect_request(str(uuid4()), uuid4())
    for fields, surface, other in [
        (ui.BROWSER, "browser", "desktop"),
        (ui.DESKTOP, "desktop", "browser"),
    ]:
        raw = report(req.model_dump())
        raw["tools"].remove(next(iter(fields)))
        value = ui.inspect_receipt(req, raw)
        assert not value[surface] and value[other]
        assert set(value) == {"status", "browser", "desktop", "driver", "version"}
    for change in [
        dict(challenge=str(uuid4())),
        dict(device_id=str(uuid4())),
        dict(mcp="other"),
        dict(readback="scalar"),
        dict(transfer="other"),
        dict(version="next"),
        dict(binary="f" * 64),
        dict(tools=["run_script"]),
        dict(tools=["click", "click"]),
        dict(screenshot="forbidden"),
    ]:
        with pytest.raises(ValueError):
            ui.inspect_receipt(req, {**report(req.model_dump()), **change})


async def test_no_probe_for_another_user_or_device_and_no_stale_receipt(
    make_client, db
):
    device = str(uuid4())
    calls = []

    class Probe:
        disconnect = False
        changed = False

        async def call(self, relay_user, method, params, *, wait_seconds):
            assert method == "ui/inventory" and wait_seconds == 15
            assert params["device_id"] == device and relay_user == "u-aaa"
            assert params["challenge"] not in calls
            calls.append(params["challenge"])
            if self.disconnect:
                async with db.begin() as session:
                    await simulate_presence(session, env, "offline")
            raw = report(params)
            if self.changed:
                raw["challenge"] = str(uuid4())
            return raw

    link = Probe()
    async with make_client(A) as client:
        env = await paired_environment(client, db, A)
        async with db.begin() as session:
            await session.execute(
                text("UPDATE workbench_environments SET device_id=:d WHERE id=:id"),
                {"id": env, "d": device},
            )
        url = f"/api/workbench/environments/{env}/ui-inventory"
        body = {"device_id": device}
        use(client, link)
        assert (
            await client.post(url, json={**body, "tool": "list_windows"})
        ).status_code == 422
        assert (
            await client.post(url, json={"device_id": str(uuid4())})
        ).status_code == 409
        assert calls == []
        reply = await client.post(url, json=body)
        assert reply.status_code == 200, reply.text
        assert reply.headers["cache-control"] == "no-store"
        assert reply.json() == dict(
            status="inspected",
            driver="cua-driver",
            version=ui.DRIVER,
            browser=True,
            desktop=True,
        )
        link.changed = True
        assert (await client.post(url, json=body)).status_code == 502
        link.changed = False
        link.disconnect = True
        assert (await client.post(url, json=body)).status_code == 409
        assert (await client.post(url, json=body)).status_code == 409
        assert len(calls) == 3
    async with make_client(B) as stranger:
        use(stranger, link)
        assert (await stranger.post(url, json=body)).status_code == 404
        assert len(calls) == 3
    async with db() as session:
        for table in (
            "workbench_calls",
            "workbench_commands",
            "workbench_budget_ledger",
        ):
            assert await session.scalar(text(f"select count(*) from {table}")) == 0
