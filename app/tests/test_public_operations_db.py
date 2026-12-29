"""The personal service picker must never publish account-only contracts."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from mcp_services_fixture import MAIL, service
from sqlalchemy import text
from test_capabilities_db import TOOLS, Remote
from test_capability_routes_db import application
from test_workbench_ledger_db import db as db

from app.domain.workbench.capabilities import CapabilityReauthRequired
from app.domain.workbench.mcp_refresh import fingerprint
from app.infrastructure.workbench import mcp_deployments as deployments
from app.infrastructure.workbench.capability_mcp import RemoteMcp
from app.infrastructure.workbench.mcp_discovery import stage_page

ROOT = "/api/workbench/method-skill-center"
SPEC = service(MAIL)
PATH = f"{ROOT}/services/{SPEC.service_id}/operations"
PICKER = ROOT + "/installations/connection"


async def publish(db, monkeypatch, listing, *, mode="complete"):
    async def discover(self, url, token, *, record_page):
        assert url == MAIL and token is None
        if mode == "login":
            raise CapabilityReauthRequired("Sign in first")
        await record_page(1, listing[:3], "second")
        if mode != "partial":
            await record_page(2, listing[3:], None)
        return listing

    monkeypatch.setattr(RemoteMcp, "discover", discover)
    async with db.begin() as s:
        attempt = await s.scalar(
            text("""
          UPDATE workbench_mcp_deployments SET status='checking'
          WHERE service_id=:id RETURNING attempt"""),
            dict(id=SPEC.service_id),
        )
    async with db() as s:
        await deployments.verify(
            s,
            deployments.get_settings(),
            SimpleNamespace(
                service_id=SPEC.service_id, revision=1, attempt=attempt, action="check"
            ),
        )


async def test_anonymous_catalog_is_pinned_and_does_not_count_private_variants(
    db, monkeypatch
):
    tools = TOOLS + [
        dict(TOOLS[0], name=f"view_{i:02}", description="Read messages")
        for i in range(20)
    ]
    await publish(db, monkeypatch, tools)
    async with db.begin() as s:
        for _ in range(2):
            attempt = uuid4()
            await s.execute(
                text("""
                INSERT INTO workbench_mcp_discoveries(id,service_id,environment,revision,config_digest,
                    scope,status,connection_id,connection_revision,owner_actor_id)
                VALUES(:id,:service,'test',1,:basis,'personal','fetching',gen_random_uuid(),1,gen_random_uuid())
            """),
                dict(id=attempt, service=SPEC.service_id, basis=SPEC.fingerprint),
            )
            private = [
                dict(TOOLS[0], description="Account-only"),
                tools[1],
                dict(TOOLS[0], name="secret"),
            ]
            await stage_page(s, SPEC, attempt, 1, private, None)
            await s.execute(
                text("""
                UPDATE workbench_mcp_discoveries SET status='complete',finished_at=now(),count=3,
                content_digest=:proof WHERE id=:id
            """),
                dict(proof=fingerprint(private), id=attempt),
            )
        assert (
            await s.scalar(text("SELECT count(*) FROM workbench_mcp_contracts")) == 23
        )
        assert (
            await s.scalar(text("SELECT count(*) FROM workbench_mcp_definitions")) == 27
        )
    from app.infrastructure.workbench.repository import WorkbenchRepository

    async def no_full_listing(*args, **kwargs):
        raise AssertionError(
            "The published page must not reload all parameter definitions"
        )

    monkeypatch.setattr(WorkbenchRepository, "staged_operations", no_full_listing)
    remote = Remote()
    async with AsyncClient(
        transport=ASGITransport(app=application(db, remote)),
        base_url="http://testserver",
    ) as http:
        selection = (
            await http.get(PICKER, params={"service_id": str(SPEC.service_id)})
        ).json()
        item = selection["services"][0]
        assert item["accounts"] == []
        listing = item["public_listing"]
        assert listing["status"] == "complete" and listing["count"] == 21
        query = dict(basis=fingerprint(tools), revision=1)
        page = await http.get(PATH, params=query)
        assert page.status_code == 200, page.text
        assert "no-store" in page.headers["Cache-Control"]
        assert "Account-only" not in page.text
        first = page.json()
        assert first["listing"] == listing
        assert first["total"] == 21 and len(first["items"]) == 10
        assert first["items"][0]["reviewed"] == dict(
            effect="send",
            operation="send",
            version="1",
            agent_approved=True,
            direct_approved=False,
        )
        assert first["items"][1]["reviewed"] is None
        found = (
            await http.get(PATH, params=dict(query, q="MESSAGES", offset=10))
        ).json()
        assert found["total"] == 20 and found["items"][-1]["name"] == "view_19"
        assert not (await http.get(PATH, params=dict(query, q="secret"))).json()[
            "items"
        ]
        for bad in (dict(query, basis="b" * 64), dict(query, revision=2)):
            assert (await http.get(PATH, params=bad)).status_code == 409
        async with db.begin() as s:
            await s.execute(
                text("UPDATE workbench_mcp_deployments SET status='stopped'")
            )
        assert (await http.get(PATH, params=query)).status_code == 404
        assert not remote.calls


@pytest.mark.parametrize("mode", ["login", "partial"])
async def test_missing_pages_do_not_become_a_public_list(db, monkeypatch, mode):
    await publish(db, monkeypatch, TOOLS, mode=mode)
    async with AsyncClient(
        transport=ASGITransport(app=application(db, Remote())),
        base_url="http://testserver",
    ) as http:
        items = (
            await http.get(PICKER, params={"service_id": str(SPEC.service_id)})
        ).json()["services"]
        if mode == "login":
            listing = items[0]["public_listing"]
            assert listing["status"] == "login"
            assert listing["count"] is None and listing["digest"] is None
        else:
            assert items == []
        assert (
            await http.get(PATH, params=dict(basis=fingerprint(TOOLS), revision=1))
        ).status_code == 404
