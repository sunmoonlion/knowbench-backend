"""Deciding on recommendations must not edit program revisions or caller bindings."""

import asyncio
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from program_control_fixture import withdraw
from sqlalchemy import text
from test_capabilities_db import OTHER, OWNER
from test_capability_routes_db import application
from test_program_contracts import program_contract
from test_resource_catalog_db import ROOT
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal

from app.domain.workbench.registry_sources import SourceDraft
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware.auth import get_web_current_user

URL = ROOT + "/program-recommendations"


async def register(db, key, version):
    async with db() as s, s.begin():
        await WorkbenchRepository(s).register_direct_revision(
            OWNER,
            key,
            version,
            SourceDraft(
                kind="script",
                name="履约核查",
                content=f"# revision {version}",
                program_contract=program_contract(),
            ),
        )


def command(row):
    return {k: row[k] for k in ("source_id", "version", "digest")} | {
        "recommend": not row["recommended"],
        "operation_id": str(uuid4()),
        "basis": row["recommendation_basis"],
    }


async def test_change_revert_clear_and_withdraw_keep_decisions_separate(db):
    key = uuid4()
    await register(db, key, 1)
    app = application(db, None)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:

        async def versions(n=2):
            response = await http.get(f"{ROOT}/sources/{key}?revision={n}")
            assert response.status_code == 200
            return response.json()

        async def summary():
            response = await http.post(
                ROOT + "/resources/search", json={"kind": "program"}
            )
            [item] = response.json()["items"]
            assert item["version_count"] == item["revision"] == 2
            return item.get("recommended_version")

        [first] = await versions(1)
        assert not first["recommended"]
        await register(db, key, 2)
        assert (await http.post(URL, json=command(first))).status_code == 409
        latest, old = await versions()
        assert await summary() is None
        initial = command(old)
        a, b = await asyncio.gather(*(http.post(URL, json=initial) for _ in range(2)))
        assert a.status_code == b.status_code == 200 and a.json() == b.json()
        assert a.json()["generation"] == 1 and await summary() == 1
        assert (await http.post(URL, json=command(latest))).status_code == 409
        assert (
            await http.post(URL, json={**initial, "recommend": False})
        ).status_code == 409
        assert (
            await http.post(URL, json={**initial, "owner": OTHER})
        ).status_code == 422

        latest, old = await versions()
        assert old["recommended"] and not latest["recommended"]
        assert (await http.post(URL, json=command(latest))).json()["generation"] == 2
        assert await summary() == 2
        original = URL + "/" + initial["operation_id"]
        assert (await http.get(original)).json() == a.json()
        assert (await http.post(URL, json=initial)).json() == a.json()
        assert await summary() == 2
        latest, old = await versions()
        assert (await http.post(URL, json=command(old))).json()["generation"] == 3
        _, old = await versions()
        assert (await http.post(URL, json=command(old))).json()["generation"] == 4
        assert await summary() is None
        assert (await http.post(URL, json=command(first))).status_code == 409

        latest, old = await versions()
        results = await asyncio.gather(
            *(http.post(URL, json=command(row)) for row in (latest, old))
        )
        assert sorted(r.status_code for r in results) == [200, 409]
        chosen = next(r.json() for r in results if r.status_code == 200)
        assert await summary() == chosen["version"]
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with s.begin():
                catalog = await repo.program_options(OWNER)
                assert [r.version for r in catalog if r.recommended] == [
                    chosen["version"]
                ]
                assert all(
                    "recommended" not in r
                    for r in await repo.direct_registrations(OWNER)
                )
                assert not await s.scalar(
                    text("select max(control_revision) from workbench_registry_sources")
                )
                assert not await s.scalar(text("select count(*) from workbench_calls"))
            await withdraw(repo, OWNER, key, chosen["version"], chosen["digest"])
            assert not any(r.recommended for r in await repo.program_options(OWNER))
        assert await summary() is None
        assert not any(r["recommended"] for r in await versions())
        assert (await http.get(original)).json() == a.json()
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await http.get(original)).status_code == 404
        assert (await http.post(URL, json=command(old))).status_code == 404
