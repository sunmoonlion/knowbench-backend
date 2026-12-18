"""HTTP installation, account ownership, immutable versions and uninstall revocation."""

import asyncio

from httpx import ASGITransport, AsyncClient
from test_capabilities_db import service
from test_capability_routes_db import application
from test_skill_installation import COMMIT, archive
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed

from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints import capability_routes as routes


class Source:
    async def fetch(self, url):
        return {
            "repository": "https://github.com/owner/repo",
            "commit": COMMIT,
            "prefix": "",
            "archive": archive(),
        }


async def test_preview_install_retry_then_remove_and_scope_rejection(db):
    _, _, sid = await seed(db)
    app = application(db, None)

    async def configured():
        async with db() as s:
            svc = service(WorkbenchRepository(s))
            svc.skill_source = Source()
            yield svc

    app.dependency_overrides[routes.service] = configured
    from uuid import uuid4

    from skill_import_fixture import BASE as base

    source_input = dict(kind="repository", url="https://github.com/owner/repo")
    preview_id = str(uuid4())
    endpoint = f"{base}/{preview_id}/confirm"
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:
        preview = await http.post(
            base, json=dict(preview_id=preview_id, source=source_input)
        )
        assert preview.status_code == 200, preview.text
        source = preview.json()
        import os
        from pathlib import Path

        if os.environ.get("CAPABILITY_UI_OUT"):
            out = Path(os.environ["CAPABILITY_UI_OUT"])
            await asyncio.to_thread(out.mkdir, parents=True, exist_ok=True)
            (out / "source-preview.json").write_text(preview.text)
        candidate = source["candidates"][0]
        body = {
            "operation_id": str(uuid4()),
            "kind": "repository",
            "path": candidate["path"],
            "digest": candidate["digest"],
        }
        tampered = await http.post(endpoint, json={**body, "digest": "b" * 64})
        assert tampered.status_code == 409
        installed = await http.post(endpoint, json=body)
        assert installed.status_code == 201, installed.text
        if os.environ.get("CAPABILITY_UI_OUT"):
            await asyncio.to_thread(
                (
                    Path(os.environ["CAPABILITY_UI_OUT"]) / "source-installed.json"
                ).write_text,
                installed.text,
            )
        asset = installed.json()
        assert asset["detail"]["source"]["commit"] == COMMIT
        assert len(asset["detail"]["files"]) == 3
        assert "resources" not in asset["detail"]
        again = await http.post(endpoint, json=body)
        assert again.json()["id"] == asset["id"]
        selection = (
            await http.get(f"/api/workbench/sessions/{sid}/capabilities")
        ).json()
        # Installing a package cannot widen an existing conversation.
        assert asset["id"] not in selection["skills"]
        _, _, later = await seed(db, root="/home/u/research/after-install")
        pinned = (
            await http.get(f"/api/workbench/sessions/{later}/capabilities")
        ).json()
        assert pinned["skill_revisions"] == {asset["id"]: asset["revision"]}
        removed = await http.post(
            f"/api/workbench/method-skill-center/skills/{asset['id']}/actions",
            json={"action": "remove", "revision": asset["revision"]},
        )
        assert removed.status_code == 200 and removed.json()["status"] == "disconnected"
        selection = (
            await http.get(f"/api/workbench/sessions/{sid}/capabilities")
        ).json()
        assert asset["id"] not in selection["skills"]
        stopped = (
            await http.get(f"/api/workbench/sessions/{later}/capabilities")
        ).json()
        assert stopped["skill_revisions"] == pinned["skill_revisions"]
        assert {"ref": asset["id"], "code": "skill_unavailable"} in stopped["issues"]
        _, _, last = await seed(db, root="/home/u/research/after-remove")
        assert (
            asset["id"]
            not in (
                await http.get(f"/api/workbench/sessions/{last}/capabilities")
            ).json()["skills"]
        )
        cannot_enable = await http.post(
            f"/api/workbench/method-skill-center/skills/{asset['id']}/actions",
            json={"action": "enable", "revision": removed.json()["revision"]},
        )
        assert cannot_enable.status_code == 409
        # A fresh installation creates a new account asset while preserving old history.
        second_id = str(uuid4())
        second = await http.post(
            base, json=dict(preview_id=second_id, source=source_input)
        )
        assert second.status_code == 200
        reinstall = await http.post(
            f"{base}/{second_id}/confirm", json={**body, "operation_id": str(uuid4())}
        )
        assert reinstall.status_code == 201 and reinstall.json()["id"] != asset["id"]
        original = (
            await http.get(f"/api/workbench/sessions/{later}/capabilities")
        ).json()
        assert original["skill_revisions"] == pinned["skill_revisions"]
        assert {"ref": asset["id"], "code": "skill_unavailable"} in original["issues"]
