"""Personal discovery races, holds, receipts and credential isolation."""

import asyncio
from uuid import uuid4

import pytest
from connection_change_fixture import confirm
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_capabilities_db import (
    OTHER,
    OWNER,
    TOOLS,
    Remote,
    approval,
    body,
    prepared,
    service,
)
from test_capability_routes_db import application, principal
from test_connection_oauth_db import Provider
from test_workbench_ledger_db import db as db
from tool_invocation_support import request_call

from app.application.workbench.mcp_refresh import refresh
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.mcp_refresh import RefreshRequest
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware.auth import get_web_current_user


def command(revision=1):
    return RefreshRequest(revision=revision, operation_id=uuid4())


class Pages(Remote):
    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.fail_page = False
        self.scans = 0

    async def discover(self, url, token, *, record_page=None):
        if not record_page:
            return await super().discover(url, token)
        self.scans += 1
        await record_page(1, self.tools[:1], "account-private-cursor")
        self.started.set()
        await asyncio.wait_for(self.finish.wait(), 10)
        if self.fail_page:
            raise CapabilityError("listing interrupted")
        await record_page(2, self.tools[1:], None)
        return self.tools


async def test_one_claim_per_account_old_entry_closed_and_unverified_page_held(db):
    remote = Pages()
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote)
        first = await svc.library.create_connection(OWNER, body())
        second = await svc.library.create_connection(OWNER, body("second-account"))
    app = application(db, remote)
    root = "/api/workbench/method-skill-center/connections/"
    path = root + first["id"] + "/refresh"
    original = command().model_dump(mode="json")
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        old = "/api/workbench/capabilities/" + first["id"] + "/actions"
        assert (
            await http.post(old, json={"action": "refresh", "revision": 1})
        ).status_code == 404
        assert remote.scans == 0
        remote.tools[0]["description"] += " changed"
        remote.fail_page = True
        task = asyncio.create_task(http.post(path, json=original))
        await asyncio.wait_for(remote.started.wait(), 5)
        other = command().model_dump(mode="json")
        running = (await http.post(path, json=other)).json()
        assert running["status"] == "fetching" and running["held"] == ["send"]
        assert (await http.post(path, json=original)).json() == running
        assert (
            await http.post(path, json={**original, "revision": 2})
        ).status_code == 409
        assert (
            await http.post(root + second["id"] + "/refresh", json=original)
        ).status_code == 409
        assert not (await http.get(root + first["id"] + "/defaults")).json()["options"][
            0
        ]["available"]
        assert (await http.get(root + second["id"] + "/defaults")).json()["options"][0][
            "available"
        ]
        remote.finish.set()
        failed = (await task).json()
        assert (
            failed["status"] == "incomplete"
            and failed["changes"] == []
            and failed["unread"]
        )
        assert (await http.get(path + "/" + other["operation_id"])).json() == failed
        assert (await http.post(path, json=original)).json() == failed
        assert remote.scans == 1 and "account-private" not in str(failed)
        async with db() as s:
            old_asset = await WorkbenchRepository(s).capability_asset(
                OWNER, first["id"]
            )
            assert old_asset["revision"] == 1 and old_asset["detail"]["tools"] == TOOLS
        remote.fail_page = False
        remote.tools = []
        saved = (await http.post(path, json=command().model_dump(mode="json"))).json()
        assert saved["publication_revision"] == 2 and saved["status"] == "complete"
        assert (
            saved["changes"][0]["kind"] == "removed"
            and saved["changes"][0]["name"] == "send"
        )
        assert (await http.get(path + "/" + original["operation_id"])).json() == failed
        history = path + "es"
        notices = (await http.get(history)).json()
        assert notices["items"] == [saved, failed] and notices["before"] is None
        assert (await http.get(history + "?before=" + saved["discovery_id"])).json()[
            "items"
        ] == [failed]
        seen = history + "/" + saved["discovery_id"] + "/seen"
        assert (await http.post(seen)).status_code == 200
        assert (await http.post(seen)).status_code == 200
        assert not (await http.get(history)).json()["items"][0]["unread"]
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await http.get(history)).status_code == 404
        assert (await http.post(seen)).status_code == 404
        assert (
            await http.get(path + "/" + original["operation_id"])
        ).status_code == 404
        assert remote.scans == 2 and not remote.calls


async def test_unchanged_personal_selection_survives_addition_but_approval_is_frozen(
    db,
):
    sid, asset, key, token, remote = await prepared(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        requested = await request_call(
            svc, sid, token, key, {"to": "original@example.test"}
        )
        call = await repo.capability_call(OWNER, requested["call_id"])
        selected = await repo.capability_selection(OWNER, sid)
        remote.tools.append(dict(TOOLS[0], name="additional"))
        first = await refresh(svc, OWNER, asset["id"], command())
        assert first.changes[0].kind == "added" and len(first.changes) == 1
        final = await refresh(svc, OWNER, asset["id"], command(2))
        assert final.status == "complete" and not final.changes
        with pytest.raises(CapabilityError):
            await svc.actions.decide(OWNER, call["id"], approval(call))
        assert (await repo.capability_selection(OWNER, sid))["detail"] == selected[
            "detail"
        ]
        view = await svc.choices.selection(OWNER, sid)
        assert view["tools"] == [key] and not view["issues"]
        assert (await svc.turns.prepare(OWNER, sid))["config"][
            "mcp_servers.sunmoon_capabilities"
        ]["enabled"]
        assert not remote.calls
        remote.tools[0]["description"] += " revised"
        revised = await refresh(svc, OWNER, asset["id"], command(3))
        assert revised.changes[0].fields == ["description", "policy"]
        assert revised.held == ["send"]
        detail = await svc.library.installation(OWNER, "connection", asset["id"], 4)
        assert str(detail["affected_sessions"][0]["id"]) == sid and detail[
            "affected_sessions"
        ][0]["operations"] == ["send"]
        repeated = await refresh(svc, OWNER, asset["id"], command(4))
        assert repeated.held == ["send"] and not repeated.changes
        assert (await svc.choices.selection(OWNER, sid))["issues"]
        assert not remote.calls


async def test_disconnect_beats_late_page(db):
    remote = Pages()
    async with db() as s, db() as other:
        svc = service(WorkbenchRepository(s), remote)
        asset = await svc.library.create_connection(OWNER, body())
        task = asyncio.create_task(refresh(svc, OWNER, asset["id"], command()))
        await asyncio.wait_for(remote.started.wait(), 5)
        await confirm(
            service(WorkbenchRepository(other)), OWNER, asset["id"], "disconnect", 1
        )
        remote.finish.set()
        result = await task
        assert result.status == "stale" and result.publication_revision is None
        final = await svc.repo.capability_asset(OWNER, asset["id"])
        assert final["status"] == "disconnected" and final["credential_ref"] is None
        assert (
            await s.scalar(
                text("SELECT count(*) FROM workbench_mcp_pages WHERE discovery_id=:id"),
                dict(id=result.discovery_id),
            )
        ) == 1


async def test_private_staging_does_not_import_tools_outside_oauth_scopes(
    db, monkeypatch
):
    provider = Provider(db, monkeypatch)
    asset = await provider.connect()
    provider.remote.tools.append(dict(TOOLS[0], name="private_out_of_scope"))
    async with db() as s:
        result = await refresh(provider.service(s), OWNER, asset["id"], command())
        assert result.status == "complete" and not result.changes
        assert (
            await s.scalars(
                text(
                    "SELECT native_name FROM workbench_mcp_definitions WHERE discovery_id=:id"
                ),
                dict(id=result.discovery_id),
            )
        ).all() == ["send"]


async def test_worker_loss_only_recovers_the_inflight_listing(db):
    remote = Pages()
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        asset = await svc.library.create_connection(OWNER, body())
        first = command()
        task = asyncio.create_task(refresh(svc, OWNER, asset["id"], first))
        await asyncio.wait_for(remote.started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with repo.transaction():
            await s.execute(
                text("""UPDATE workbench_mcp_discoveries
                SET started_at=now()-interval '3 minutes' WHERE connection_id=:asset"""),
                dict(asset=asset["id"]),
            )
        old = await repo.refresh_receipt(OWNER, asset["id"], first.operation_id)
        assert old is not None and old.status == "unknown"
        assert await refresh(svc, OWNER, asset["id"], first) == old
        assert await refresh(svc, OWNER, asset["id"], command()) == old
        assert remote.scans == 1 and not remote.calls
        check = await svc.library.installation(OWNER, "connection", asset["id"], 1)
        assert all(
            f["eligibility"] == "held" for f in check["operation_evidence"].values()
        )


async def test_large_catalog_published_once_without_activating_new_tools(db):
    sid, asset, key, _, remote = await prepared(db)
    async with db() as session:
        svc = service(WorkbenchRepository(session), remote)
        remote.tools.extend(dict(TOOLS[0], name=f"addition_{i}") for i in range(145))
        request = command()
        result = await refresh(svc, OWNER, asset["id"], request)
        assert result.status == "complete" and len(result.changes) == 145
        assert result == await refresh(svc, OWNER, asset["id"], request)
        view = await svc.choices.selection(OWNER, sid)
        assert view["tools"] == [key] and not view["issues"]
        assert not remote.calls
