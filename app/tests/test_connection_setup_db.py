"""Real database and routing. A lookup, including a replay, must not contact the provider."""

import asyncio
from uuid import uuid4

import pytest
from connection_change_fixture import confirm
from httpx import ASGITransport, AsyncClient
from mcp_services_fixture import enable_identity
from sqlalchemy import text
from test_capabilities_db import OTHER, OWNER, Remote, body, service
from test_capability_routes_db import application, principal
from test_mcp_refresh_db import Pages
from test_workbench_ledger_db import db as db

from app.application.workbench.mcp_refresh import refresh
from app.domain.workbench.capabilities import ConnectionRenew
from app.domain.workbench.errors import IdempotencyConflict, StaleStateVersion
from app.domain.workbench.mcp_refresh import RefreshRequest
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware.auth import get_web_current_user

ROOT = "/api/workbench/method-skill-center/"
CREATE = ROOT + "connections"
LOOKUP = ROOT + "connection-results"


class Waiting(Remote):
    def __init__(self):
        super().__init__()
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()
        self.scans = 0

    async def discover(self, *args, **kwargs):
        self.scans += 1
        self.entered.set()
        await asyncio.wait_for(self.resume.wait(), 10)
        return await super().discover(*args, **kwargs)


async def test_admission_precedes_network_and_owner_can_only_recover_the_exact_attempt(
    db,
):
    remote = Waiting()
    app = application(db, remote)
    params = body().model_dump(mode="json")
    url = LOOKUP + "/" + params["operation_id"]
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as client:
        assert (
            await client.post("/api/workbench/capabilities/connections", json=params)
        ).status_code == 404
        assert (await client.get(url)).status_code == 404
        assert (await client.get(LOOKUP)).json() == {"items": [], "before": None}
        pending = asyncio.create_task(client.post(CREATE, json=params))
        await asyncio.wait_for(remote.entered.wait(), 5)
        assert (await client.get(url)).json()["status"] == "checking"
        assert (await client.post(CREATE, json=params)).status_code == 409
        assert (
            await client.post(CREATE, json={**params, "token": "substitution"})
        ).status_code == 409
        assert remote.scans == 1
        remote.resume.set()
        response = await pending
        assert response.status_code == 201
        saved = response.json()
        receipt = (await client.get(url)).json()
        assert receipt["connection_id"] == saved["id"] and receipt["revision"] == 1
        assert receipt["status"] == "connected"
        assert all(
            key not in str(receipt)
            for key in (
                params["token"],
                "request_digest",
                "credential_ref",
                "expected_subject",
            )
        )
        assert (await client.get(LOOKUP)).json()["items"] == [receipt]
        assert (await client.post(CREATE, json=params)).json() == saved
        assert (
            await client.post(
                "/api/workbench/capabilities/" + saved["id"] + "/renew",
                json={"token": "replacement", "revision": 1},
            )
        ).status_code == 404
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await client.get(url)).status_code == 404
        assert (
            await client.get(LOOKUP, params={"before": params["operation_id"]})
        ).status_code == 404
        assert not (await client.get(LOOKUP)).json()["items"]
        app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
        async with db() as s:
            await confirm(
                service(WorkbenchRepository(s)), OWNER, saved["id"], "disconnect", 1
            )
        assert (await client.get(url)).json() == receipt
        assert (await client.post(CREATE, json=params)).status_code == 409
        assert remote.scans == 1 and not remote.calls
        async with db() as s:
            assert (
                await s.scalar(text("SELECT count(*) FROM workbench_capability_assets"))
                == 1
            )
            assert not await s.scalar(
                text("SELECT count(*) FROM workbench_mcp_credentials")
            )
            assert not await s.scalar(text("SELECT count(*) FROM workbench_calls"))


async def test_first_verified_account_is_saved_before_complete_listing_and_retrieval_never_retries(
    db, monkeypatch
):
    await enable_identity(db, monkeypatch)
    remote = Pages()
    remote.fail_page = True
    cmd = body()
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote)
        task = asyncio.create_task(svc.library.create_connection(OWNER, cmd))
        await asyncio.wait_for(remote.started.wait(), 5)
        async with db() as other:
            repo = WorkbenchRepository(other)
            result = await repo.setup_result(OWNER, cmd.operation_id)
            assert result.status == "discovering"
            raw = await repo.capability_asset(OWNER, str(result.connection_id))
            assert raw["credential_ref"] and raw["detail"]["tools"] == []
            assert (
                await other.scalar(
                    text(
                        "SELECT count(*) FROM workbench_mcp_pages WHERE discovery_id=:id"
                    ),
                    dict(id=result.discovery_id),
                )
                == 1
            )
            with pytest.raises(StaleStateVersion):
                await service(repo, remote).library.create_connection(OWNER, cmd)
        remote.finish.set()
        a = await task
        result = await svc.repo.setup_result(OWNER, cmd.operation_id)
        assert result.status == "incomplete" and not a["detail"]["tools"]
        assert await svc.library.create_connection(OWNER, cmd) == a
        assert remote.scans == 1
        remote.fail_page = False
        follow = await refresh(
            svc, OWNER, a["id"], RefreshRequest(operation_id=uuid4(), revision=1)
        )
        assert follow.status == "complete" and follow.publication_revision == 2
        assert await svc.repo.setup_result(OWNER, cmd.operation_id) == result
        assert not remote.calls


async def test_one_rotation_only_and_same_number_with_another_token_denied(
    db, monkeypatch
):
    await enable_identity(db, monkeypatch)
    remote = Pages()
    remote.finish.set()
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        a = await svc.library.create_connection(OWNER, body())
        cmd = ConnectionRenew(operation_id=uuid4(), revision=1, token="replacement")
        saved = await svc.library.renew(OWNER, a["id"], cmd)
        assert await svc.library.renew(OWNER, a["id"], cmd) == saved
        with pytest.raises(IdempotencyConflict):
            await svc.library.renew(
                OWNER, a["id"], cmd.model_copy(update=dict(token="other"))
            )
        r = await repo.setup_result(OWNER, cmd.operation_id)
        assert r.status == "connected" and r.revision == 2 and r.target_revision == 1
        assert remote.scans == 2 and not remote.calls
        assert (
            await s.scalar(text("SELECT count(*) FROM workbench_mcp_credentials")) == 1
        )


async def test_cancelled_worker_does_not_reenter_the_provider(db):
    remote = Waiting()
    cmd = body()
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote)
        task = asyncio.create_task(svc.library.create_connection(OWNER, cmd))
        await asyncio.wait_for(remote.entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    async with db.begin() as s:
        await s.execute(
            text(
                "UPDATE workbench_mcp_setups SET started_at=now()-interval '3 minutes'"
            )
        )
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote)
        assert (
            await svc.repo.setup_result(OWNER, cmd.operation_id)
        ).status == "unknown"
        with pytest.raises(StaleStateVersion):
            await svc.library.create_connection(OWNER, cmd)
        assert remote.scans == 1
        assert not await s.scalar(
            text("SELECT count(*) FROM workbench_mcp_credentials")
        )
        assert not await s.scalar(
            text("SELECT count(*) FROM workbench_capability_assets")
        )
        assert not await s.scalar(text("SELECT count(*) FROM workbench_calls"))
