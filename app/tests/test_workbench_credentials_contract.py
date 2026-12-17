"""Exercise the exact browser contract after a real write, without reading source text."""

import asyncio
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text
from test_workbench_ledger_db import db as db
from test_workbench_routes import A, B
from test_workbench_routes import make_client as make_client

from app.interfaces.endpoints.workbench_routes import credential_cipher

pytestmark = pytest.mark.asyncio
BASE = "/api/workbench/credentials"
FIELDS = set(
    "id connection_id revision updated_at sandbox_id provider hint status base_url connection_name model_names created_at revoked_at".split()
)


def client(make_client):
    http = make_client(A)
    cipher = Fernet(Fernet.generate_key())
    http._transport.app.dependency_overrides[credential_cipher] = lambda: cipher
    return http


def create(**kwargs):
    return {
        **dict(
            operation=str(uuid4()),
            connection_name="mine",
            provider="kimi",
            api_key="test-" + str(uuid4()),
            model_names=["kimi-k3", "kimi-k3", "second"],
        ),
        **kwargs,
    }


def edit(view, **kwargs):
    return create(
        revision=view["revision"], basis=view["basis"], api_key=None, **kwargs
    )


async def test_current_page_receipt_and_legacy_request(make_client, db):
    http = client(make_client)
    body = create()
    legacy = {"provider": "kimi", "api_key": body["api_key"]}
    r = await http.post(BASE, json=legacy)
    assert r.status_code == 422 and body["api_key"] not in r.text
    for value in ("••••3456", "********", "masked...****"):
        r = await http.post(BASE, json=create(api_key=value))
        assert r.status_code == 422 and value not in r.text
    for q in ("?limit=0", "?status=stale", "?cursor=bogus"):
        assert (await http.get(BASE + q)).status_code == 422
    assert (await http.get(BASE)).json()["credentials"] == []
    posted = await http.post(BASE, json=body)
    assert posted.status_code == 201
    assert body["api_key"] not in posted.text
    item = posted.json()
    assert item == (await http.get(BASE + "/receipts/" + body["operation"])).json()
    assert (await http.post(BASE, json=body)).status_code == 409
    key = item["id"]
    assert (await http.post(BASE + f"/{key}/revoke")).status_code in (404, 405)
    second = create(provider="other")
    assert (await http.post(BASE, json=second)).status_code == 201
    first = (await http.get(BASE + "?limit=1")).json()
    assert first["cursor"] and len(first["credentials"]) == 1
    after = (await http.get(BASE + "?cursor=" + first["cursor"])).json()
    assert after["cursor"] is None
    row = after["credentials"][0]
    assert set(row) == FIELDS and row["id"] == key
    assert row["model_names"] == ["kimi-k3", "second"] and row["revision"] == 1
    assert (await http.get(BASE + "?provider=kimi&status=active")).json()[
        "credentials"
    ] == [row]
    other = make_client(B)
    assert (await other.get(BASE + "/receipts/" + body["operation"])).status_code == 404
    assert (await other.get(BASE + "/" + key + "/impact")).status_code == 404
    assert (await other.get(BASE + "?cursor=" + first["cursor"])).json()[
        "credentials"
    ] == []


async def test_concurrent_edit_then_change_of_destination(make_client, db, caplog):
    http = client(make_client)
    initial = create()
    saved = (await http.post(BASE, json=initial)).json()
    target = BASE + "/" + saved["id"]
    impact = (await http.get(target + "/impact")).json()
    assert initial["api_key"] not in str(impact)
    results = await asyncio.gather(
        *(
            http.put(target, json=edit(impact, connection_name=name))
            for name in ["alpha", "beta"]
        )
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    before = (await http.get(target + "/impact")).json()
    assert before["revision"] == 2
    body = edit(before, base_url="https://test.example.org/v1")
    for secret in (None, initial["api_key"]):
        assert (
            await http.put(target, json={**body, "api_key": secret})
        ).status_code == 400
    updated = {**body, "api_key": "new-" + str(uuid4())}
    result = await http.put(target, json=updated)
    assert result.status_code == 200
    assert (
        initial["api_key"] not in caplog.text and updated["api_key"] not in caplog.text
    )
    current = result.json()
    assert (
        current["connection_id"] == saved["connection_id"]
        and current["id"] != saved["id"]
    )
    assert (await http.get(target + "/impact")).status_code == 404
    assert len((await http.get(BASE)).json()["credentials"]) == 1
    async with db() as session:
        assert (
            await session.scalar(
                text("SELECT ciphertext FROM workbench_credentials WHERE replaced")
            )
            == ""
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM workbench_connection_changes")
            )
            == 3
        )


async def test_mount_excludes_disable_across_provisioning_commits(make_client, db):
    from app.infrastructure.workbench.repository import WorkbenchRepository

    http = client(make_client)
    saved = (await http.post(BASE, json=create())).json()
    target = BASE + "/" + saved["id"]
    view = (await http.get(target + "/impact")).json()
    blocked = dict(
        operation=str(uuid4()), revision=view["revision"], basis=view["basis"]
    )
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.relay_identity_operation(A):
            await repo.commit()
            response = await http.post(target + "/disable", json=blocked)
            assert (
                response.status_code == 409
                and response.json()["code"] == "relay_identity_busy"
            )
    assert (
        await http.get(BASE + "/receipts/" + blocked["operation"])
    ).status_code == 404
    assert (await http.get(target + "/impact")).json() == view
    decision = dict(blocked, operation=str(uuid4()))
    assert (await http.post(target + "/disable", json=decision)).status_code == 200


async def test_cursor_keeps_the_original_boundary_when_edited(make_client, db):
    http = client(make_client)
    ids = []
    for name in ("one", "two", "three"):
        ids.append(
            (await http.post(BASE, json=create(connection_name=name))).json()["id"]
        )
    first = (await http.get(BASE + "?limit=2")).json()
    assert [c["id"] for c in first["credentials"]] == [ids[2], ids[1]]
    target = BASE + "/" + ids[1]
    view = (await http.get(target + "/impact")).json()
    assert (
        await http.put(target, json=edit(view, connection_name="changed"))
    ).status_code == 200
    rest = (await http.get(BASE + "?cursor=" + first["cursor"])).json()
    assert [c["id"] for c in rest["credentials"]] == [ids[0]]
    assert (await http.get(BASE + "?cursor=" + ids[1])).status_code == 422
    assert (
        await http.get(BASE + "?cursor=" + "9" * 20 + "." + "a" * 32)
    ).status_code == 422
