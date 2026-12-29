"""Changing a connection cannot carry a stale preview, credential or permission forward."""

import asyncio
from uuid import uuid4

import pytest
from connection_change_fixture import confirm
from httpx import ASGITransport, AsyncClient
from operation_defaults_fixture import choose_defaults
from sqlalchemy import text
from test_capabilities_db import OTHER, OWNER, body, prepared, service
from test_capability_routes_db import application, principal
from test_connection_oauth_db import Provider
from test_mcp_refresh_db import Pages
from test_workbench_ledger_db import db as db

from app.application.workbench.connection_changes import change, preview
from app.domain.workbench.capabilities import CapabilityError, ConnectionRenew
from app.domain.workbench.connection_changes import ConnectionChange
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware.auth import get_web_current_user

ROOT = "/api/workbench/method-skill-center/connections/"


def request(review):
    return ConnectionChange(
        action=review.action,
        revision=review.revision,
        basis=review.basis,
        operation_id=uuid4(),
    )


async def test_review_again_on_new_defaults_and_old_entry_removed(db):
    sid, asset, key, _, remote = await prepared(db)
    uid = asset["id"]
    app = application(db, remote)
    root = ROOT + uid
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        old = {"action": "disable", "revision": 1}
        assert (
            await http.post("/api/workbench/capabilities/" + uid + "/actions", json=old)
        ).status_code == 404
        assert (
            await http.post(
                "/api/workbench/method-skill-center/skills/" + uid + "/actions",
                json=old,
            )
        ).status_code == 404
        url = root + "/impact?action=pause"
        first = (await http.get(url)).json()
        assert first["affected"][0]["id"] == sid and first["impact"]["sessions"] == 1
        async with db() as s:
            repo = WorkbenchRepository(s)
            await choose_defaults(
                service(repo, remote), OWNER, asset, chat=[key], work=[key]
            )
        post = root + "/changes"
        data = {
            "action": "pause",
            "revision": 1,
            "operation_id": str(uuid4()),
            "basis": first["basis"],
        }
        assert (await http.post(post, json=data)).status_code == 409
        current = (await http.get(url)).json()
        assert current["impact"]["chat"] == current["impact"]["work"] == 1
        assert (await http.get(post + "/" + data["operation_id"])).status_code == 404
        data.update(basis=current["basis"], operation_id=str(uuid4()))
        a, b = await asyncio.gather(*[http.post(post, json=data) for _ in range(2)])
        assert a.is_success and a.json() == b.json()
        assert (
            a.json()["status"] == "disabled" and a.json()["publication_revision"] == 2
        )
        assert (
            await http.post(post, json={**data, "action": "disconnect"})
        ).status_code == 409
        assert (await http.get(post + "/" + data["operation_id"])).json() == a.json()
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await http.get(root + "/impact?action=resume")).status_code == 404
        assert (await http.get(post + "/" + data["operation_id"])).status_code == 404
        assert (await http.post(post, json=data)).status_code == 404
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        assert not (await repo.connection_defaults(OWNER))[uid]["choices"]
        with pytest.raises(CapabilityError):
            await svc.library.renew(
                OWNER,
                uid,
                ConnectionRenew(operation_id=uuid4(), revision=2, token="replacement"),
            )
        receipt = await confirm(svc, OWNER, uid, "resume", 2)
        assert receipt.status == "active" and receipt.discovery_id
        assert not (await repo.connection_defaults(OWNER))[uid]["choices"]
        assert (await svc.choices.selection(OWNER, sid))["issues"] and not remote.calls
        assert (
            await s.scalar(
                text("SELECT count(*) FROM workbench_mcp_connection_changes")
            )
            == 2
        )


async def test_no_late_resume_after_local_disconnect_and_no_extra_listing(db):
    remote = Pages()
    async with db() as s, db() as second:
        svc = service(WorkbenchRepository(s), remote)
        other = service(WorkbenchRepository(second), remote)
        uid = (await svc.library.create_connection(OWNER, body()))["id"]
        await confirm(svc, OWNER, uid, "pause", 1)
        reviewed, _ = await preview(svc, OWNER, uid, "resume")
        cmd = request(reviewed)
        task = asyncio.create_task(change(svc, OWNER, uid, cmd))
        await asyncio.wait_for(remote.started.wait(), 6)
        running = await change(other, OWNER, uid, cmd)
        assert running.status == "checking" and running.discovery_id
        stop = await confirm(other, OWNER, uid, "disconnect", 2)
        assert (
            stop.impact.listing
            and stop.status == "disconnected"
            and stop.external == "self"
        )
        remote.finish.set()
        stale = await task
        assert stale.status == "stale" and (await change(svc, OWNER, uid, cmd)) == stale
        assert remote.scans == 1
        current = await svc.repo.capability_asset(OWNER, uid)
        assert current["status"] == "disconnected" and current["credential_ref"] is None


async def test_incomplete_resume_and_explicit_retry_retain_restrictions(db):
    remote = Pages()
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote)
        uid = (await svc.library.create_connection(OWNER, body()))["id"]
        await confirm(svc, OWNER, uid, "pause", 1)
        remote.fail_page = True
        remote.tools[0]["description"] += " changed"
        remote.finish.set()
        failed = await confirm(svc, OWNER, uid, "resume", 2)
        assert failed.status == "incomplete"
        assert (await svc.repo.capability_asset(OWNER, uid))["status"] == "disabled"
        remote.fail_page = False
        assert (await confirm(svc, OWNER, uid, "resume", 2)).status == "active"
        await confirm(svc, OWNER, uid, "pause", 3)
        await confirm(svc, OWNER, uid, "resume", 4)
        view = await svc.library.installation(OWNER, "connection", uid, 5)
        assert view["refresh"].held == ["send"] and remote.scans == 3


async def test_reject_account_switch_before_loading_operations(db, monkeypatch):
    provider = Provider(db, monkeypatch)
    asset = await provider.connect()
    uid = asset["id"]
    async with db() as s:
        svc = provider.service(s)
        await confirm(svc, OWNER, uid, "pause", 1)
        provider.account = "unrelated-account"

        async def unexpected(*args, **kwargs):
            pytest.fail("Do not use an unverified account")

        monkeypatch.setattr(provider.remote, "discover", unexpected)
        result = await confirm(svc, OWNER, uid, "resume", 2)
        assert result.status == "reauth_required" and result.publication_revision == 3
        updated = await svc.repo.capability_asset(OWNER, uid)
        assert (
            not updated["credential_ref"]
            and updated["detail"]["oauth"]["account_id"] != provider.account
        )


async def test_local_disconnect_commits_before_revoke_no_resend(db, monkeypatch):
    provider = Provider(db, monkeypatch)
    uid = (await provider.connect())["id"]
    revoked = []

    async def uncertain(*args):
        async with db() as read:
            item = await WorkbenchRepository(read).capability_asset(OWNER, uid)
            assert item["status"] == "disconnected" and item["credential_ref"] is None
        revoked.append(1)
        raise CapabilityError("unconfirmed")

    monkeypatch.setattr(provider.transport, "revoke", uncertain)
    async with db() as s:
        svc = provider.service(s)
        impact, _ = await preview(svc, OWNER, uid, "disconnect")
        cmd = request(impact)
        result = await change(svc, OWNER, uid, cmd)
        assert result.external == "unconfirmed"
        assert await change(svc, OWNER, uid, cmd) == result and len(revoked) == 2
