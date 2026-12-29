"""Exercise the actual router, response schemas and scoped MCP protocol."""

import json
from datetime import UTC
from pathlib import Path

import pytest
from httpx import AsyncClient
from skill_import_fixture import install_example
from test_capabilities_db import OTHER, OWNER, approval, prepared, service
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal
from tool_invocation_support import ObservedCapabilityTransport

from app.bootstrap.api import create_app
from app.domain.workbench.capability_contract import (
    Selection,
)
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints import capability_routes as routes
from app.interfaces.http.middleware.auth import get_web_current_user
from core.config import Settings
from scripts.capability_models import MODELS


def application(db, remote):
    app = create_app(Settings())

    async def capability_service():
        async with db() as s:
            yield service(WorkbenchRepository(s), remote)

    app.dependency_overrides[routes.service] = capability_service
    app.dependency_overrides[routes.method_read_service] = capability_service
    app.dependency_overrides[routes.require_workbench_enabled] = lambda: None
    app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
    return app


async def test_gateway_rejects_turn_generation_without_gateway_credential(db):
    sid, _, _, token, remote = await prepared(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            row = await repo.capability_selection(OWNER, sid, lock=True)
            runtime = row["runtime"]
            runtime["token_hash"] = runtime.pop("gateway_hash")
            await repo.capability_runtime(OWNER, sid, runtime)

    async with AsyncClient(
        transport=ObservedCapabilityTransport(application(db, remote), db),
        base_url="http://testserver",
    ) as http:
        result = await http.post(
            f"/api/mcp/capabilities/{sid}",
            headers={"Authorization": "Bearer " + token},
            json={"id": 1, "method": "tools/list"},
        )
    assert result.status_code == 403
    assert "result" not in result.json()
    assert not remote.calls


@pytest.mark.parametrize(
    "change", ["purpose", "account", "disconnect", "recipient", "unchanged"]
)
async def test_result_requires_original_selection_and_active_account(db, change):
    from connection_change_fixture import confirm
    from selection_fixture import selected_proofs
    from test_capabilities_db import body, required_runtime
    from tool_invocation_support import request_call

    from app.domain.workbench.capabilities import SelectionPut, tool_key

    sid, asset, key, token, remote = await prepared(db, result_recipient="8" * 64)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote)
        staged = await request_call(svc, sid, token, key, {"to": "r@example.test"})
        call = await repo.capability_call(OWNER, staged["call_id"])
        done = await svc.actions.decide(OWNER, call["id"], approval(call))
        assert done["status"] == "succeeded"
        runtime = await required_runtime(repo, sid)
        async with repo.transaction():
            await repo.capability_runtime_event(
                sid, runtime["scope_id"], runtime["turn_id"], started=False
            )
        if change == "account":
            second = await svc.library.create_connection(
                OWNER,
                body("another-account").model_copy(
                    update={
                        "name": "Second",
                        "account_label": "other@example.test",
                        "token": "another-token",
                    }
                ),
            )
            key = tool_key(second["id"], "send")
        selection = await svc.choices.selection(OWNER, sid)
        if change in ("purpose", "account"):
            await svc.choices.save_selection(
                OWNER,
                sid,
                SelectionPut(
                    revision=selection["revision"],
                    tool_proofs=selected_proofs(selection, key),
                    purpose="Another purpose"
                    if change == "purpose"
                    else "Notify one recipient",
                ),
            )
        next_turn = await svc.turns.prepare(
            OWNER, sid, result_recipient=("9" if change == "recipient" else "8") * 64
        )
        headers = next_turn["config"]["mcp_servers.sunmoon_capabilities"][
            "http_headers"
        ]
        if change == "disconnect":
            await confirm(svc, OWNER, asset["id"], "disconnect", 1)
    async with AsyncClient(
        transport=ObservedCapabilityTransport(application(db, remote), db),
        base_url="http://testserver",
    ) as http:
        response = await http.post(
            f"/api/mcp/capabilities/{sid}",
            headers=headers,
            json={
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "action_result",
                    "arguments": {"call_id": call["id"]},
                },
            },
        )
        if change == "unchanged":
            assert response.status_code == 200
            receipt = json.loads(response.json()["result"]["content"][0]["text"])
            assert receipt["status"] == "succeeded"
            assert receipt["result"]["content"][0]["text"] == "sent"
        else:
            assert "result" not in response.json() and "sent" not in response.text
            assert response.status_code == 403
        history = await http.get(f"/api/workbench/sessions/{sid}/capability-calls")
        assert [(v["id"], v["status"]) for v in history.json()["calls"]] == [
            (call["id"], "succeeded")
        ]
        assert len(remote.calls) == 1


async def test_http_contract_authentication_approval_and_mcp_scope(db):
    sid, asset, key, token, remote = await prepared(db)
    app = application(db, remote)
    async with AsyncClient(
        transport=ObservedCapabilityTransport(app, db), base_url="http://testserver"
    ) as http:
        assert (await http.get("/api/workbench/capabilities")).status_code == 404
        url = "/api/workbench/method-skill-center/installations/connection"
        data = (await http.get(url)).json()
        assert data["asset"] is None and "assets" not in data
        pin = {"asset_id": asset["id"], "revision": asset["revision"]}
        assert (
            await http.get(url, params={"asset_id": asset["id"]})
        ).status_code == 409
        assert (
            await http.get(url, params={**pin, "revision": asset["revision"] + 1})
        ).status_code == 409
        result = await http.get(url, params=pin)
        assert (
            "only-server-knows" not in result.text
            and "no-store" in result.headers["cache-control"]
        )
        assert result.json()["asset"]["detail"]["tools"][0]["key"] == key
        selection = (
            await http.get(f"/api/workbench/sessions/{sid}/capabilities")
        ).json()
        assert Selection.model_validate(selection)
        url = f"/api/mcp/capabilities/{sid}"
        assert (
            await http.post(url, json={"id": 1, "method": "initialize"})
        ).status_code == 401
        auth = {"Authorization": "Bearer " + token}
        inventory = (
            await http.post(url, headers=auth, json={"id": 1, "method": "tools/list"})
        ).json()["result"]["tools"]
        # No user question is preparing. This gateway cannot propose a continuation.
        assert {t["name"] for t in inventory} == {key, "action_result"}
        request = {
            "id": 2,
            "method": "tools/call",
            "params": {"name": key, "arguments": {"to": "r@example.test"}},
        }
        staged = (await http.post(url, headers=auth, json=request)).json()
        call_id = json.loads(staged["result"]["content"][0]["text"])["call_id"]
        listed = (
            await http.get(f"/api/workbench/sessions/{sid}/capability-calls")
        ).json()
        call = listed["calls"][0]
        assert call["id"] == call_id and not remote.calls
        from app.infrastructure.storage.postgres import get_db_session

        async def route_session():
            async with db() as session:
                yield session

        app.dependency_overrides[get_db_session] = route_session
        async with db() as session:
            stored = await WorkbenchRepository(session).capability_call(OWNER, call_id)
        url_decision = f"/api/workbench/interactions/{stored['interaction_id']}/respond"
        invalid = {"token": "x" * 32}
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await http.post(url_decision, json=invalid)).status_code == 404
        app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
        assert (await http.post(url_decision, json=invalid)).status_code == 422
        done = await http.post(
            f"/api/workbench/capability-calls/{call_id}/decision",
            json=approval(call).model_dump(),
        )
        assert done.status_code == 200 and done.json()["status"] == "succeeded"
        assert len(remote.calls) == 1
        result = (
            await http.post(
                url,
                headers=auth,
                json={
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "action_result",
                        "arguments": {"call_id": call_id},
                    },
                },
            )
        ).json()
        assert (
            json.loads(result["result"]["content"][0]["text"])["status"] == "succeeded"
        )
        async with db() as session:
            reads = await WorkbenchRepository(session).list_events(session_id=sid)
            assert not [e for e in reads if e["type"] == "capability/resource_read"]
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (
            await http.get(f"/api/workbench/sessions/{sid}/capabilities")
        ).status_code == 404
        assert (
            await http.post(
                f"/api/workbench/capability-calls/{call_id}/decision",
                json=approval(call).model_dump(),
            )
        ).status_code == 404


ROOT = Path(__file__).resolve().parents[1]


def test_regenerate_capabilities_and_consumer_samples(tmp_path):
    import os
    import shutil
    import subprocess
    import sys

    script = Path("scripts/export_capability_contract.py")
    (tmp_path / script.parent).mkdir()
    (tmp_path / "contracts").mkdir()
    shutil.copyfile(ROOT / script, tmp_path / script)
    consumer = tmp_path / "web"
    (consumer / "contracts").mkdir(parents=True)
    (consumer / "tests/fixtures").mkdir(parents=True)
    subprocess.run(
        [sys.executable, "-B", str(script), "--consumer", str(consumer)],
        cwd=tmp_path,
        check=True,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    for name in ("capabilities-v1.json", "capabilities-v1.samples.json"):
        expected = (ROOT / "contracts" / name).read_bytes()
        assert (tmp_path / "contracts" / name).read_bytes() == expected
        assert (consumer / "contracts/provider-locks" / name).read_bytes() == expected
    samples = consumer / "tests/fixtures/capabilities-v1.samples.json"
    assert samples.read_bytes() == (ROOT / "contracts" / samples.name).read_bytes()
    actual = json.loads(samples.read_bytes())["Selection"]["available_skills"]
    assert actual[0]["detail"]["dependency_status"][0]["status"] == "selected"


def test_provider_schema_export_is_current():
    artifact = json.loads((ROOT / "contracts/capabilities-v1.json").read_text())
    assert {"LinkControl", "Correction", "PublicCorrection", "Label"} <= set(
        artifact["models"]
    )
    assert set(artifact["models"]) == {m.__name__ for m in MODELS}
    for model in MODELS:
        assert _standalone(artifact, model.__name__) == model.model_json_schema()


def _standalone(document: dict, model: str) -> dict:
    # Each model must round-trip exactly, including discriminator mappings.
    # Pydantic qualifies same-named definitions only in the shared document.
    local = {}
    sources = {}

    def restore(value):
        if isinstance(value, dict):
            return {k: restore(v) for k, v in value.items()}
        if isinstance(value, list):
            return [restore(item) for item in value]
        if isinstance(value, str) and value.startswith("#/$defs/"):
            name = value.removeprefix("#/$defs/")
            short = name.rsplit("__", 1)[-1]
            assert sources.setdefault(short, name) == name
            if short not in local:
                local[short] = None
                local[short] = restore(document["$defs"][name])
            return "#/$defs/" + short
        return value

    root = document["models"][model]["$ref"].removeprefix("#/$defs/")
    result = restore(document["$defs"][root])
    if local:
        result["$defs"] = local
    return result


@pytest.mark.parametrize(
    "name", ["skill_files", "skill_read", "action_result", "request_session_operation"]
)
async def test_withdrawn_helper_disappears_from_active_gateway_and_cannot_read(
    db, name
):
    from sqlalchemy import text
    from test_skill_package_db import package, token
    from test_workbench_ledger_db import seed

    if name == "request_session_operation":
        from test_operation_needs_db import original

        sid, _, remote, auth = await original(db)
        gateway_token = auth["Authorization"].split()[1]
        args = {"operation": "send", "reason": "Notify"}
    elif name == "action_result":
        sid, _, _, gateway_token, remote = await prepared(db)
        args = {"call_id": sid}
    else:
        remote = None
        _, _, sid = await seed(db)
        async with db() as session:
            svc = service(WorkbenchRepository(session), remote)
            skill = await install_example(svc, OWNER, package())
            from test_skill_package_db import select_skill

            await select_skill(svc, sid, skill)
            scope = await svc.turns.prepare(OWNER, sid)
        gateway_token = token(scope)
        args = {"skill_id": skill["id"]}
        if name == "skill_read":
            args["path"] = "SKILL.md"
    url = f"/api/mcp/capabilities/{sid}"
    headers = {"Authorization": "Bearer " + gateway_token}
    async with AsyncClient(
        transport=ObservedCapabilityTransport(application(db, remote), db),
        base_url="http://testserver",
    ) as http:
        listing = {"id": 1, "method": "tools/list"}
        before = (await http.post(url, headers=headers, json=listing)).json()
        assert name in {t["name"] for t in before["result"]["tools"]}
        from app.application.workbench.gateway_helpers import helper_revisions

        async with db() as session, session.begin():
            await session.execute(
                text(
                    "DELETE FROM workbench_registry_service_functions WHERE provider='knowbench' AND name=:name AND version=:version"
                ),
                {"name": name, "version": helper_revisions()[name].version},
            )
        after = (await http.post(url, headers=headers, json=listing)).json()
        assert name not in {t["name"] for t in after["result"]["tools"]}
        response = (
            await http.post(
                url,
                headers=headers,
                json={
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": args},
                },
            )
        ).json()
        assert "registration changed" in str(response)


async def test_invalid_tool_name_and_non_object_arguments_never_stage_an_action(db):
    from httpx import ASGITransport

    sid, _, key, token, remote = await prepared(db)
    async with AsyncClient(
        transport=ASGITransport(app=application(db, remote)),
        base_url="http://testserver",
    ) as http:
        for params, code in [
            ({}, 400),
            ({"name": []}, 400),
            ({"name": key, "arguments": []}, 403),
        ]:
            result = await http.post(
                f"/api/mcp/capabilities/{sid}",
                headers={"Authorization": "Bearer " + token},
                json={"id": 2, "method": "tools/call", "params": params},
            )
            assert result.status_code == code
        calls = await http.get(f"/api/workbench/sessions/{sid}/capability-calls")
        assert not calls.json()["calls"]
    assert not remote.calls


async def test_unavailable_knowledge_reader_does_not_exchange_identity_or_consent(db):
    from datetime import datetime
    from uuid import uuid4

    from httpx import ASGITransport

    _, _, _, _, remote = await prepared(db)
    app = application(db, remote)

    async def unexpected():
        pytest.fail("Unconfigured service requested the user's access token")

    app.dependency_overrides[routes.get_web_knowbase_token_provider] = lambda: (
        unexpected
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        url = f"/api/workbench/capability-calls/{uuid4()}/knowbase-read"
        get = await http.get(url)
        post = await http.post(
            url,
            json={
                "expires_at": datetime.now(UTC).isoformat(),
                "sha256": "c" * 64,
                "subject_digest": "b" * 64,
            },
        )
        for result in (get, post):
            assert (
                result.status_code == 409
                and result.json()["code"] == "capability_unavailable"
            )
    assert not remote.calls
