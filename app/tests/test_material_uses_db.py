"""Real task, project and session bindings with a controlled KnowBase HTTP peer."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from test_capabilities_db import service
from test_formal_method_use_routes_db import application
from test_resource_history_db import populate
from test_workbench_ledger_db import OTHER, OWNER
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal

from app.bootstrap.workbench import knowbase_v2
from app.infrastructure.external.knowbase_data_v2 import KnowbaseDataV2
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware.auth import (
    get_web_current_user,
    get_web_knowbase_token_provider,
)


async def token():
    return "owner-token"


class Peer:
    def __init__(self):
        self.data = dict(
            grant_id=str(uuid4()),
            material_id=str(uuid4()),
            version_no=2,
            revision=2,
            reference=f"knowbench:run:{uuid4()}",
            process="delegation",
            scope="content",
            state="active",
            expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            revoked_at=None,
            withdrawal_id=None,
            preview_id=str(uuid4()),
            in_flight=1,
            released=2,
            other_items=1,
            independent=0,
        )
        self.action = dict(
            operation_id=str(uuid4()), revision=2, preview_id=self.data["preview_id"]
        )
        g, m = self.data["grant_id"], self.data["material_id"]
        self.path = f"/api/workbench/material-uses/{g}/{m}/2"
        self.expected = f"/run-grants/{g}/materials/{m}/versions/2/use"
        self.sent = []
        self.drop = False

    def send(self, req):
        assert req.headers["authorization"] == "Bearer owner-token"
        if req.method == "POST":
            assert req.url.path.endswith(self.expected + "/withdraw")
            self.sent.append(json.loads(req.content))
            assert self.sent == [self.action]
            self.data.update(
                state="revoked",
                withdrawal_id=self.action["operation_id"],
                revoked_at=datetime.now(UTC).isoformat(),
            )
            if self.drop:
                raise httpx.ReadTimeout("lost")
        elif not req.url.path.endswith(self.expected):
            return httpx.Response(404, json={"code": "grant_not_found"})
        return httpx.Response(200, json=self.data)

    def connect(self, db):
        app = application(db, service)
        client = KnowbaseDataV2(
            {"KNOWBASE_INTERNAL_URL": "https://localhost"},
            transport=httpx.MockTransport(self.send),
        )
        app.dependency_overrides[knowbase_v2] = lambda: client
        app.dependency_overrides[get_web_knowbase_token_provider] = lambda: token
        self.app = app
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver"
        )

    async def pin(self, db, task):
        async with db.begin() as session:
            repo = WorkbenchRepository(session)
            await repo.insert_task_resolution(
                dict(
                    task_id=task,
                    resolution_id="material-test",
                    revision=1,
                    consumer="expert:synthetic@1",
                    params={},
                    status="planning",
                    grant_ref=self.data["reference"],
                )
            )
            await repo.pin_task_data(
                task,
                [
                    dict(
                        source="knowbase",
                        item_id=self.data["material_id"],
                        grant_id=self.data["grant_id"],
                        version_no=2,
                        name="private-title",
                        media_type="text/plain",
                        size_bytes=8,
                        sha256="1" * 64,
                        basis="display",
                        basis_ref="app:knowbench",
                    )
                ],
            )


@pytest.mark.parametrize("lost", [False, True])
async def test_use_is_bound_to_the_actual_signed_task(db, lost):
    sid, task = await populate(db, 1)
    peer = Peer()
    async with peer.connect(db) as http:
        url = peer.path
        assert (await http.get(url)).status_code == 404
        await peer.pin(db, task)
        found = await http.get(url)
        assert found.status_code == 200, found.text[:180]
        assert "no-store" in found.headers["cache-control"]
        result = found.json()
        assert result["session_id"] == str(sid) and result["task_id"] == str(task)
        assert result["commission_id"] and result["project_id"] and not result["closed"]
        assert "private-title" not in found.text and not peer.sent
        assert (await http.get(url[:-1] + "1")).status_code == 404
        post = url + "/withdraw"
        peer.app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await http.get(url)).status_code == 404
        assert (await http.post(post, json=peer.action)).status_code == 404
        peer.app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
        assert (
            await http.post(post, json=dict(peer.action, version_no=3))
        ).status_code == 422
        assert (await http.get(url + "?version_no=3")).status_code == 422
        leaf = uuid4()
        assert (
            await http.get(url + f"?method_call_id={leaf}&method_call_id={leaf}")
        ).status_code == 422
        assert (
            await http.post(post + f"?method_call_id={leaf}", json=peer.action)
        ).status_code == 422
        assert not peer.sent
        peer.drop = lost
        done = await http.post(post, json=peer.action)
        assert done.status_code == (503 if lost else 200), done.text[:180]
        receipt = (await http.get(url)).json()["receipt"]
        assert (
            receipt["state"] == "revoked"
            and receipt["withdrawal_id"] == peer.action["operation_id"]
        )
        assert peer.sent == [peer.action]


async def test_invisible_or_finished_commission_cannot_change_an_item(db):
    sid, task = await populate(db, 1)
    peer = Peer()
    await peer.pin(db, task)
    async with peer.connect(db) as http:
        original = peer.data["reference"]
        peer.data["reference"] = f"knowbench:run:{uuid4()}"
        assert (await http.get(peer.path)).status_code == 404
        peer.data["reference"] = original
        async with db.begin() as s:
            await s.execute(
                text("UPDATE workbench_tasks SET state='SUCCEEDED' WHERE id=:id"),
                {"id": task},
            )
        assert (await http.get(peer.path)).json()["closed"]
        assert (
            await http.post(peer.path + "/withdraw", json=peer.action)
        ).status_code == 409
        async with db.begin() as s:
            await s.execute(
                text(
                    "UPDATE workbench_sessions SET origin='knowlab-test' WHERE id=:sid"
                ),
                {"sid": sid},
            )
        assert (await http.get(peer.path)).status_code == 404
        assert not peer.sent


async def test_session_read_uses_the_registered_conversation(db):
    from test_workbench_ledger_db import seed

    _, _, sid = await seed(db)
    peer = Peer()
    chat = str(uuid4())
    peer.data.update(reference=chat, process="session")
    async with peer.connect(db) as http:
        assert (await http.get(peer.path)).status_code == 404
        async with db.begin() as session:
            await WorkbenchRepository(session).set_knowbase_session(
                sid, chat, datetime.now(UTC) + timedelta(minutes=15)
            )
        found = await http.get(peer.path)
        assert found.status_code == 200, found.text[:180]
        row = found.json()
        assert (
            row["session_id"] == str(sid)
            and row["task_id"] is None
            and row["commission_id"] is None
        )
        async with db.begin() as session:
            await WorkbenchRepository(session).set_knowbase_session(
                sid, str(uuid4()), datetime.now(UTC) + timedelta(minutes=15)
            )
        assert (
            await http.post(peer.path + "/withdraw", json=peer.action)
        ).status_code == 404
        assert not peer.sent


async def test_method_return_must_resolve_the_leaf_in_the_owned_task(db):
    from app.application.workbench.method_calls import root_call

    sid, tid = await populate(db, 1)
    peer = Peer()
    async with db.begin() as s:
        repo = WorkbenchRepository(s)
        task = await repo.get_task(str(tid), owner_actor_id=OWNER, for_update=True)
        root = await root_call(repo, task)
    leaf = str(root["id"])
    node = dict(
        method_id=str(uuid4()),
        call_id=leaf,
        definition_digest="sha256:" + "c" * 64,
        version=1,
    )
    data = peer.data
    receipt = dict(
        grant_id=data["grant_id"],
        method_call_id=leaf,
        sha256="f" * 64,
        revision=1,
        read=dict(
            task_id=str(tid),
            path=[node],
            material_id=data["material_id"],
            version_no=2,
            purpose="verify",
        ),
        expires_at=data["expires_at"],
        state="active",
        withdrawal_id=None,
        revoked_at=None,
        preview_id=str(uuid4()),
        released=1,
        in_flight=0,
    )

    def lookup(req):
        assert (
            req.method == "GET" and req.headers["authorization"] == "Bearer owner-token"
        )
        return httpx.Response(200, json={"receipt": receipt})

    peer.send = lookup
    async with peer.connect(db) as http:
        url = peer.path + "?method_call_id=" + leaf
        found = await http.get(url)
        assert found.status_code == 200, found.text[:200]
        row = found.json()
        assert (
            row["session_id"] == str(sid) and row["receipt"]["method_call_id"] == leaf
        )
        for wrong in (
            url.replace(leaf, str(uuid4())),
            url.replace(data["material_id"], str(uuid4())),
            url.replace(data["grant_id"], str(uuid4())),
        ):
            assert (await http.get(wrong)).status_code == 404
        wrong = str(uuid4())
        node["call_id"] = receipt["method_call_id"] = wrong
        assert (await http.get(url.replace(leaf, wrong))).status_code == 404
