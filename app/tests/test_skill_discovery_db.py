"""Discovery is fixed once. Preference revisions and version pins cannot replace an existing scope."""

import asyncio
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from skill_import_fixture import install_example
from sqlalchemy import text
from test_capabilities_db import Remote, service
from test_capability_routes_db import application
from test_skill_package_db import package
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db

from app.infrastructure.workbench.repository import WorkbenchRepository

ROOT = "/api/workbench/method-skill-center/skill-discovery"


async def test_new_discovery_only_for_chosen_types_and_explicit_empty_selection(db):
    async with db() as s:
        repo = WorkbenchRepository(s)
        asset = await install_example(service(repo), OWNER, package())
        assert (await repo.discovery_settings(OTHER)).revision == 0
    async with AsyncClient(
        transport=ASGITransport(app=application(db, Remote())),
        base_url="http://testserver",
    ) as http:
        initial = await http.get(ROOT)
        assert initial.json() == {"revision": 0, "chat": True, "work": True}
        body = {**initial.json(), "operation_id": str(uuid4()), "chat": False}
        posted = await asyncio.gather(*[http.put(ROOT, json=body) for _ in range(2)])
        assert all(
            r.json() == {"revision": 1, "chat": False, "work": True} for r in posted
        )
        assert (await http.put(ROOT, json={**body, "work": False})).status_code == 409
        assert (
            await http.put(ROOT, json={**body, "operation_id": str(uuid4())})
        ).status_code == 409
        sessions = {}
        for kind in ["chat", "work", "expert"]:
            _, _, sid = await seed(db, kind=kind, root="/home/u/research/" + kind)
            url = f"/api/workbench/sessions/{sid}/capabilities"
            sessions[kind] = url
            view = (await http.get(url)).json()
            assert view["skills"] == ([asset["id"]] if kind == "work" else [])
            assert view["skill_mode"] == ("auto" if kind == "work" else "explicit")
        update = await http.put(
            ROOT,
            json={
                "operation_id": str(uuid4()),
                "revision": 1,
                "chat": True,
                "work": False,
            },
        )
        assert update.json()["revision"] == 2
        assert (await http.get(sessions["chat"])).json()["skills"] == []
        url = sessions["work"]
        original = (await http.get(url)).json()
        assert original["skill_revisions"] == {asset["id"]: asset["revision"]}
        rev = original["revision"]
        assert (
            await http.put(
                url, json={"revision": rev, "skill_mode": "auto", "skills": []}
            )
        ).status_code == 422
        assert (
            await http.put(
                url,
                json={
                    "revision": rev,
                    "skill_revisions": {asset["id"]: asset["revision"] + 1},
                },
            )
        ).status_code == 409
        empty = await http.put(url, json={"revision": rev, "skill_revisions": {}})
        assert empty.json()["skills"] == [] and empty.json()["skill_mode"] == "explicit"
        assert (
            await http.put(
                url,
                json={"revision": rev, "skill_revisions": original["skill_revisions"]},
            )
        ).status_code == 409
        assert (await http.get(url)).json()["skills"] == []
        async with db() as s:
            assert (
                await s.scalar(text("SELECT count(*) FROM workbench_skill_discovery"))
                == 2
            )
            assert (
                await WorkbenchRepository(s).discovery_settings(OTHER)
            ).revision == 0


async def test_unverified_scope_and_digest_change_never_follow_current_installation(db):
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        asset = await install_example(svc, OWNER, package())
        _, _, sid = await seed(db)
        initial = await svc.choices.selection(OWNER, sid)
        assert initial["skills"] == [asset["id"]]
        async with repo.transaction():
            await s.execute(
                text(
                    "UPDATE workbench_capability_selections SET detail=jsonb_set(detail,ARRAY['skill_snapshot',cast(:id as text),'digest'],to_jsonb('different'::text)) WHERE session_id=:sid"
                ),
                {"id": asset["id"], "sid": sid},
            )
        changed = await svc.choices.selection(OWNER, sid)
        assert {"ref": asset["id"], "code": "revision_changed"} in changed["issues"]
        assert not (await svc.turns.prepare(OWNER, sid))["config"][
            "mcp_servers.sunmoon_capabilities"
        ]["enabled"]
        async with repo.transaction():
            await s.execute(
                text(
                    "UPDATE workbench_capability_selections SET detail=detail-'skill_snapshot' WHERE session_id=:sid"
                ),
                {"sid": sid},
            )
        legacy = await svc.choices.selection(OWNER, sid)
        assert (
            not legacy["skills"]
            and {"ref": "skills", "code": "scope_unverified"} in legacy["issues"]
        )
        assert not (await svc.turns.prepare(OWNER, sid))["config"][
            "mcp_servers.sunmoon_capabilities"
        ]["enabled"]
