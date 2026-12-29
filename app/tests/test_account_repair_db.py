"""One expired provider account cannot disable its sibling or inherit its current rights."""

import mcp_services_fixture as mcp
import pytest
from connection_change_fixture import confirm
from httpx import ASGITransport, AsyncClient
from selection_fixture import selected_proofs
from test_capabilities_db import approval, body
from test_capabilities_db import service as basic_service
from test_capability_routes_db import application, routes
from test_connection_oauth_db import Provider
from test_resource_catalog_db import ROOT
from test_resource_grants_db import query
from test_resource_history_db import search
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal
from tool_invocation_support import request_call

from app.domain.workbench.capabilities import (
    CapabilityReauthRequired,
    SelectionPut,
    tool_key,
)
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware.auth import get_web_current_user


async def account_pair(db, monkeypatch):
    # The provider gives both identities the same display name.
    p = Provider(db, monkeypatch)
    _, _, sid = await seed(db)
    p.issue_refresh = False
    project = await p.connect()
    key = tool_key(project["id"], project["detail"]["tools"][0]["name"])
    async with db() as session:
        svc = p.service(session)
        current = await svc.choices.selection(OWNER, sid)
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=current["revision"],
                tool_proofs=selected_proofs(current, key),
                purpose="Project receipt",
            ),
        )
        scope = await svc.turns.prepare(OWNER, sid)
        token = scope["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
        staged = await request_call(svc, sid, token, key, {"to": "project"})
        call = await svc.repo.capability_call(OWNER, staged["call_id"])
        done = await svc.actions.decide(OWNER, call["id"], approval(call))
        assert done["status"] == "succeeded"
    p.expire()
    p.issue_refresh = True
    p.account = "personal"
    private = await p.connect()
    with pytest.raises(CapabilityReauthRequired):
        await p.lease(project)
    async with db() as session:
        svc = p.service(session)
        private = await svc.repo.capability_asset(OWNER, private["id"])
        assert private["credential_ref"] is not None
        expired = await svc.repo.capability_asset(OWNER, project["id"])
        assert expired["status"] == "reauth_required"
        assert expired["credential_ref"] is None
    return p, sid, expired, private, call["id"]


async def test_reauthorize_only_the_expired_account_and_keep_original_receipt(
    db, monkeypatch
):
    p, sid, project, private, call = await account_pair(db, monkeypatch)
    assert project["id"] != private["id"]
    assert project["name"] == private["name"]
    assert project["detail"]["account_label"] != private["detail"]["account_label"]
    app = application(db, p.remote)

    async def service():
        async with db() as session:
            yield p.service(session)

    app.dependency_overrides[routes.service] = service
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:

        async def catalog(**filters):
            res = await http.post(
                ROOT + "/resources/search", json={"kind": "mcp", **filters}
            )
            assert res.status_code == 200
            return res.json()

        async def receipt():
            res = await http.get(ROOT + "/usage/" + str(call))
            assert res.status_code == 200
            row = res.json()
            assert row["asset_id"] == project["id"] and row["version"] == "1"
            assert row["status"] == "succeeded"
            return row["current"]

        for term in ("Office", "read mail", "Account"):
            accounts = (await catalog(term=term))["items"]
            assert {a["id"] for a in accounts} == {project["id"], private["id"]}
            assert all(
                a["origin"] == "Office" and a["purpose"] == "Read mail"
                for a in accounts
            )
        [problem] = (await catalog(attention=True))["items"]
        assert problem["id"] == project["id"] and problem["status"] == "reauth_required"
        visible = await query(http)
        [active] = visible["items"]
        assert active["grant_id"] == private["id"]
        [gap] = visible["gaps"]
        assert gap["asset_id"] == project["id"]
        assert gap["state"] == "reauth_required"
        assert gap["account"] == project["detail"]["account_label"]
        [old] = (await query(http, view="inactive"))["items"]
        assert old["grant_id"] == project["id"]
        assert {path["state"] for path in old["paths"]} == {"reauth_required"}
        assert not (await query(http, asset_id=private["id"]))["gaps"]
        assert not (await search(http, asset_id=private["id"]))["matched"]
        assert (await search(http, asset_id=project["id"]))["matched"] == 1
        assert await receipt() == "reauth_required"
        p.account = project["detail"]["oauth"]["account_id"]
        fixed = await p.connect(asset=project)
        assert fixed["id"] == project["id"] and fixed["revision"] > project["revision"]
        assert not (await catalog(attention=True))["items"]
        current = await query(http)
        assert not current["gaps"] and current["matched"] == 2
        assert (await query(http, asset_id=private["id"]))["items"] == [active]
        assert await receipt() == "changed"
        page = await catalog(term="Office", limit=1)
        with monkeypatch.context() as unavailable:
            mcp.directory(unavailable)
            assert not (await catalog(term="Office"))["total"]
            assert not (await catalog(term="Read mail"))["total"]
            [entry] = (await catalog(asset_id=private["id"]))["items"]
            assert entry["attention"] and entry["status"] == "disabled"
            assert not entry["origin"] and not entry["purpose"]
            stale = await http.post(
                ROOT + "/resources/search",
                json={
                    "term": "Office",
                    "kind": "mcp",
                    "limit": 1,
                    "page": 2,
                    "revision": page["revision"],
                },
            )
            assert stale.status_code == 409
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        for asset in (private, fixed):
            assert not (await catalog(asset_id=asset["id"]))["items"]
            assert not (await query(http, view="all", asset_id=asset["id"]))["items"]
            assert not (await search(http, asset_id=asset["id"]))["matched"]
        assert (await http.get(ROOT + "/usage/" + str(call))).status_code == 404
    async with db() as session:
        svc = p.service(session)
        selected = await svc.repo.capability_selection(OWNER, sid)
        assert selected["detail"]["tools"] == [
            tool_key(project["id"], project["detail"]["tools"][0]["name"])
        ]
        personal = await svc.repo.capability_asset(OWNER, private["id"])
        assert personal["credential_ref"] == private["credential_ref"]
    assert (await p.lease(private))[1] == "test-access-2"
    assert len(p.remote.calls) == 1 and p.grants == ["authorization_code"] * 3


async def test_paused_or_disconnected_accounts_are_not_reauthorization_requests(db):
    app = application(db, None)
    async with (
        db() as session,
        AsyncClient(transport=ASGITransport(app), base_url="http://testserver") as http,
    ):
        svc = basic_service(WorkbenchRepository(session))
        asset = await svc.library.create_connection(OWNER, body())
        for action, state in (("pause", "disabled"), ("disconnect", "disconnected")):
            await confirm(svc, OWNER, asset["id"], action, asset["revision"])
            asset = await svc.repo.capability_asset(OWNER, asset["id"])
            page = await query(http, view="inactive", asset_id=asset["id"])
            [issue] = page["gaps"]
            assert (
                issue["state"] == state
                and issue["account"] == asset["detail"]["account_label"]
            )
            [grant] = page["items"]
            assert grant["revision"] == str(asset["revision"])
            assert {p["state"] for p in grant["paths"]} == {state}
