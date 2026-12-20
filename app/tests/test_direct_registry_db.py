import asyncio
import hashlib
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from test_auth_routes_security import FakeAuthService, session
from test_capabilities_db import OTHER, OWNER, service
from test_formal_method_use_routes_db import application
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal

from app.interfaces.http.middleware import auth


@pytest.mark.parametrize(
    "kind,content", [("script", "print(1)\n"), ("instruction", "逐行核对。\n")]
)
async def test_author_registers_without_skill_or_incubation(
    db, monkeypatch, kind, content
):
    app = application(db, service)
    del app.dependency_overrides[auth.get_web_current_user]
    browser = session("web", "profile:read").model_copy(
        update={"principal": principal(OWNER)}
    )
    other = browser.model_copy(update={"principal": principal(OTHER)})
    monkeypatch.setattr(
        auth, "web_auth_service", FakeAuthService({"author": browser, "other": other})
    )
    base = "/api/workbench/method-skill-center/sources"
    sid = str(uuid4())
    path = f"{base}/{sid}/1"
    draft = {"name": "reconcile", "kind": kind, "content": content}
    if kind == "script":
        draft["program_contract"] = {
            "purpose": "Verify a registered program revision",
            "input_schema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "output_schema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "entrypoint": {"kind": "script_file", "path": "reconcile.py"},
            "environment": {"runtime": "python", "version": "3.13", "dependencies": []},
        }
    digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as client:
        assert (await client.get(path, params={"digest": digest})).status_code == 401
        client.cookies.set(auth._web_profile.session_cookie_name, "author")
        headers = {
            "X-CSRF-Token": browser.csrf_token,
            "Origin": next(iter(auth._web_profile.frontend_origins)),
        }
        assert (await client.put(path, json=draft)).status_code == 403
        assert (await client.get(base)).status_code == 404
        assert (
            await client.get("/api/workbench/method-skill-center")
        ).status_code == 404
        versions = f"{base}/{sid}?revision=1"
        if kind == "instruction":
            assert (
                await client.put(path, json=draft, headers=headers)
            ).status_code == 422
            assert (await client.get(versions)).status_code == 404
            return
        r1, r2 = await asyncio.gather(
            *(client.put(path, json=draft, headers=headers) for _ in range(2))
        )
        assert r1.status_code == r2.status_code == 200, (r1.text, r2.text)
        assert (
            r1.json()
            == r2.json()
            == {
                "source_id": sid,
                "version": 1,
                "name": "reconcile",
                "kind": kind,
                "digest": digest,
                "program_contract": draft["program_contract"],
            }
        )
        assert (await client.get(versions)).json() == [r1.json()]
        edit = {**draft, "content": "updated\n"}
        assert (await client.put(path, json=edit, headers=headers)).status_code == 409
        assert (
            await client.put(f"{base}/{sid}/3", json=edit, headers=headers)
        ).status_code == 409
        assert (
            await client.put(f"{base}/{sid}/2", json=edit, headers=headers)
        ).status_code == 200
        assert (await client.put(path, json=draft, headers=headers)).json() == r1.json()
        assert (await client.get(versions)).status_code == 409
        result = await client.get(f"{base}/{sid}?revision=2")
        assert [r["version"] for r in result.json()] == [2, 1]
        assert all("content" not in r for r in result.json())
        got = await client.get(path, params={"digest": digest})
        assert (
            got.json()["content"] == content
            and "no-store" in got.headers["cache-control"]
        )
        assert (
            await client.get(path, params={"digest": "sha256:" + "0" * 64})
        ).status_code == 404
        client.cookies.set(auth._web_profile.session_cookie_name, "other")
        assert (await client.get(versions)).status_code == 404
        assert (await client.get(path, params={"digest": digest})).status_code == 404

        latest = f"{base}/{sid}/2"
        pin = {
            "digest": "sha256:" + hashlib.sha256(edit["content"].encode()).hexdigest()
        }
        assert (
            await client.delete(latest, params=pin, headers=headers)
        ).status_code == 404
        client.cookies.set(auth._web_profile.session_cookie_name, "author")
        assert (await client.delete(latest, params=pin)).status_code == 403
        assert (
            await client.delete(path, params={"digest": digest}, headers=headers)
        ).status_code == 409
        results = await asyncio.gather(
            *(client.delete(latest, params=pin, headers=headers) for _ in range(2))
        )
        assert all(
            r.status_code == 200 and r.json() == {"withdrawn": True} for r in results
        )
        assert (await client.get(versions)).status_code == 404
        assert (await client.put(path, json=draft, headers=headers)).status_code == 409
