"""网页路由：用依赖覆盖注入 web 身份与测试库；验开关、归属、幂等、命令入队、事件游标。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from commission_client import cancel_commission
from environment_fixture import simulate_presence
from httpx import ASGITransport, AsyncClient
from model_connection_fixture import preference_request
from sqlalchemy import text
from test_workbench_ledger_db import db as db  # noqa: F401
from turn_model_fixture import turn_body, turn_preview

from app.bootstrap.api import create_app
from app.domain.security import Principal
from app.domain.workbench.engine_release import CODEX_VERSION, LINK_VERSION
from app.infrastructure.storage.postgres import get_db_session
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints.workbench_routes import require_workbench_enabled
from app.interfaces.http.middleware.auth import (
    get_web_current_user,
    get_web_knowbase_token_provider,
)
from core.config import Settings


def principal(actor_id: str) -> Principal:
    now = datetime.now(UTC)
    return Principal(
        actor_type="user",
        subject=f"sub-{actor_id}",
        issuer="https://casdoor.test",
        app="knowbench",
        surface="web",
        audience="web",
        policy_version="knowbench-web-v2",
        actor_id=uuid.UUID(actor_id),
        roles=("user",),
        scopes=frozenset({"web"}),
        authenticated_at=now,
        expires_at=now + timedelta(hours=1),
    )


@pytest.fixture
def make_client(db, monkeypatch):  # noqa: F811
    monkeypatch.setenv("WORKBENCH_ENABLED", "true")
    app = create_app(Settings())

    async def override_db():
        async with db() as s:
            yield s

    app.dependency_overrides[get_db_session] = override_db
    # get_settings 是缓存的：开关用依赖覆盖，不靠环境变量
    app.dependency_overrides[require_workbench_enabled] = lambda: None

    # 请专家时才换的 knowbase 用户令牌（SDD 0042）：测试里不经 Casdoor，要用的测试自己换掉
    async def no_knowbase_token() -> str:
        raise AssertionError("this test did not expect a knowbase token")

    app.dependency_overrides[get_web_knowbase_token_provider] = lambda: (
        no_knowbase_token
    )

    def as_user(actor_id: str):
        app.dependency_overrides[get_web_current_user] = lambda: principal(actor_id)
        client = AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        )

        async def seed_sandbox(
            url="ws://sandbox:47800",
            token_ref="env:APP_SERVER_TOKEN",
            codex_version=None,
        ):
            async with db() as session:
                repo = WorkbenchRepository(session)
                async with repo.transaction():
                    return await repo.register_sandbox(
                        owner_actor_id=actor_id,
                        app_server_url=url,
                        token_ref=token_ref,
                        codex_version=codex_version,
                    )

        from cryptography.fernet import Fernet

        client.directory_cipher = Fernet(Fernet.generate_key())

        async def seed_directory_reader(environment_id):
            from app.interfaces.endpoints.workbench_routes import optional_agent_service

            class Reader:
                async def call(self, relay_user, method, params):
                    assert method == "fs/getMetadata"
                    assert params["device_id"] == device
                    return {"type": "dir"}

            async with db() as session:
                repo = WorkbenchRepository(session)
                async with repo.transaction():
                    env = await repo.get_environment(
                        environment_id, owner_actor_id=actor_id
                    )
                    device = env.get("device_id") or str(uuid.uuid4())
                    reported = await repo.report_environment(
                        owner_actor_id=actor_id,
                        name=env["name"],
                        agent_version=env["agent_version"],
                        codex_version=env["codex_version"],
                        roots=env["roots"],
                        ceiling=env["ceiling"],
                        device_id=device,
                    )
                    assert reported == environment_id
                    await repo.put_relay_identity(
                        actor_id,
                        relay_user="fixture-" + actor_id,
                        agent_token_ciphertext=client.directory_cipher.encrypt(
                            b"test"
                        ).decode(),
                        sandbox_token_ciphertext=client.directory_cipher.encrypt(
                            b"test"
                        ).decode(),
                    )
            app.dependency_overrides[optional_agent_service] = Reader

        client.seed_directory_reader = seed_directory_reader
        client.seed_sandbox = seed_sandbox
        return client

    as_user.app = app  # type: ignore[attr-defined]  # 要换别的依赖的测试用
    return as_user


A = str(uuid.uuid4())
B = str(uuid.uuid4())


async def bootstrap(http):
    env = (
        await http.post(
            "/api/workbench/environments",
            json={
                "name": "pc",
                "roots": ["/home/u/research"],
                "agent_version": LINK_VERSION,
                "codex_version": CODEX_VERSION,
            },
        )
    ).json()["environment_id"]
    sb = await http.seed_sandbox()
    await http.seed_directory_reader(env)
    made = await http.post(
        "/api/workbench/projects",
        json={"title": "proj", "request_id": str(uuid.uuid4())},
    )
    project = made.json()["id"]
    linked = await http.put(
        f"/api/workbench/projects/{project}/directory",
        json={
            "environment_id": env,
            "workspace_root": "/home/u/research",
            "path": "proj",
        },
    )
    assert linked.status_code == 200
    r = await http.post(
        "/api/workbench/sessions",
        json={"kind": "work", "project_id": project},
    )
    assert r.status_code == 201, r.text
    return env, sb, r.json()["session_id"]


async def test_expert_intake_can_select_latest_user_question_beyond_event_page(
    make_client, db
):
    async with make_client(A) as http:
        _, _, sid = await bootstrap(http)
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                await repo.append_event(
                    session_id=sid,
                    kind="turn",
                    event_type="turn/requested",
                    payload={"text": "original"},
                )
                await s.execute(
                    text("""insert into workbench_session_events
                    (id, session_id, cursor, kind, event_type, payload)
                    select gen_random_uuid(), :sid, n, 'turn', 'turn/completed', '{}'::jsonb
                    from generate_series(3, 1000) n"""),
                    {"sid": sid},
                )
                latest = await repo.append_event(
                    session_id=sid,
                    kind="turn",
                    event_type="turn/requested",
                    payload={"by": "user", "text": "updated"},
                )
                await repo.append_event(
                    session_id=sid,
                    kind="turn",
                    event_type="turn/requested",
                    payload={"by": "expert", "text": "other"},
                )
            activity = await repo.latest_activity_events(session_id=sid, after_cursor=2)
            assert [(e["cursor"], e["type"]) for e in activity] == [
                (1000, "turn/completed"),
                (1002, "turn/requested"),
            ]
        result = await http.get(
            f"/api/workbench/sessions/{sid}/events",
            params={"latest_user_prompt": "true"},
        )
        assert result.status_code == 200
        events = result.json()["events"]
        assert [(event["id"], event["payload"]["text"]) for event in events] == [
            (str(latest["id"]), "updated")
        ]


async def test_session_turn_handover_and_events(make_client, db):  # noqa: F811
    async with make_client(A) as http:
        env, sb, sid = await bootstrap(http)
        r = await http.get(f"/api/workbench/sessions/{sid}")
        assert r.status_code == 200 and r.json()["session"]["wheel"] == "user"
        r = await http.post(
            f"/api/workbench/sessions/{sid}/turns",
            json=await turn_body(http, sid, "hello", "req-1"),
        )
        assert r.status_code == 202 and r.json()["cursor"] == 2
        r = await http.get(f"/api/workbench/sessions/{sid}/events")
        assert [e["type"] for e in r.json()["events"]] == [
            "session/created",
            "turn/requested",
        ] and r.json()["next_cursor"] == 2
        assert r.json()["linked_cursors"] is True
        assert [e["previous_visible_cursor"] for e in r.json()["events"]] == [0, 1]
        r = await http.get(f"/api/workbench/sessions/{sid}/events", params={"after": 2})
        assert r.json()["events"] == [] and r.json()["next_cursor"] == 2
        source = sid
        project = (await http.get(f"/api/workbench/sessions/{source}")).json()[
            "session"
        ]["project_id"]
        sid = (
            await http.post(
                "/api/workbench/sessions",
                json={"kind": "expert", "project_id": project},
            )
        ).json()["session_id"]
        body = {
            "idempotency_key": "k-0000-0001",
            "profile_id": "DATA_QUERY",
            "original_input": {"text": "核对附注"},
            "budget_limit": "10",
        }
        from internal_task_fixture import task_in_session

        from app.domain.workbench.errors import IdempotencyConflict

        for _ in range(2):
            r = await http.post(f"/api/workbench/sessions/{sid}/handover", json=body)
            assert r.status_code == 404
        args = (db, A, sid, body["idempotency_key"])
        first = await task_in_session(*args, question="核对附注", limit="10")
        assert first["created"]
        task_id = first["task_id"]
        same = await task_in_session(*args, question="核对附注", limit="10")
        assert same["task_id"] == task_id and not same["created"]
        with pytest.raises(IdempotencyConflict):
            await task_in_session(*args, question="别的", limit="10")
        r = await http.post(
            f"/api/workbench/sessions/{sid}/turns",
            json=await turn_body(http, sid, "sneak"),
        )
        assert r.status_code == 409 and r.json()["code"] == "wheel_held_by_other"
        r = await http.get(f"/api/workbench/tasks/{task_id}")
        assert r.status_code == 200 and r.json()["task"]["state"] == "RECEIVED"
        assert set(r.json()) == {"task"} and "pack_snapshot" not in r.json()["task"]
        assert all(
            "pack_snapshot" not in t
            for t in (await http.get("/api/workbench/tasks")).json()["tasks"]
        )
        base = f"/api/workbench/tasks/{task_id}"
        assert (await http.get(base + "/artifacts")).status_code == 404
        assert (
            await http.get(base + f"/handoffs/{task_id}/artifacts/{task_id}")
        ).status_code == 404
        assert (await http.put(base + "/handoffs", json={})).status_code == 405
        status = await http.get(base + "/handoffs")
        assert status.status_code == 200 and status.json() == {"parents": []}
        assert "no-store" in status.headers["Cache-Control"]

        r = await cancel_commission(http, task_id)
        assert r.status_code == 202 and r.json()["state"] == "CANCELLED"
        r = await http.get(f"/api/workbench/sessions/{sid}")
        assert r.json()["session"]["wheel"] == "user"
    async with db() as s:
        rows = await s.execute(
            text(
                "select kind from workbench_commands where session_id = :s order by created_at"
            ),
            {"s": sid},
        )
        assert [x[0] for x in rows.all()] == ["session.start_thread", "task.drive"]
        commands = await s.execute(
            text(
                "select kind from workbench_commands where session_id=:s order by created_at"
            ),
            {"s": source},
        )
        assert commands.scalars().all() == ["session.start_thread", "turn.start"]


async def test_other_user_sees_nothing(make_client):
    async with make_client(A) as http:
        env, sb, sid = await bootstrap(http)
        body = await turn_body(http, sid, "x", "intruder")
    async with make_client(B) as http:
        assert (await http.get(f"/api/workbench/sessions/{sid}")).status_code == 404
        assert (
            await http.get(f"/api/workbench/sessions/{sid}/events")
        ).status_code == 404
        assert (
            await http.post(
                f"/api/workbench/sessions/{sid}/turns",
                json=body,
            )
        ).status_code == 404
        assert (await http.get("/api/workbench/sessions")).json()["sessions"] == []


async def test_validation_and_root_whitelist(make_client):
    async with make_client(A) as http:
        assert (await http.post("/api/workbench/sandboxes", json={})).status_code == 405
        env = (
            await http.post(
                "/api/workbench/environments",
                json={"name": "pc", "roots": ["/home/u/research"]},
            )
        ).json()["environment_id"]
        sb = await http.seed_sandbox()
        for directory in ("/etc", "/home/u/research/allowed"):
            old = {"environment_id": env, "sandbox_id": sb, "project_root": directory}
            for body in (
                old,
                {**old, "thread_settings": {"sandbox": "workspace-write"}},
            ):
                response = await http.post("/api/workbench/sessions", json=body)
                assert response.status_code == 422
        assert (await http.get("/api/workbench/projects")).json()["projects"] == []
        assert (await http.get("/api/workbench/sessions")).json()["sessions"] == []
        made = (
            await http.post(
                "/api/workbench/projects",
                json={"title": "proj", "request_id": str(uuid.uuid4())},
            )
        ).json()
        r = await http.put(
            "/api/workbench/projects/" + made["id"] + "/directory",
            json={"environment_id": env, "workspace_root": "/etc", "path": ""},
        )
        assert r.status_code == 400 and r.json()["code"] == "root_outside_whitelist"


async def test_disabled_flag_hides_everything(db, monkeypatch):  # noqa: F811
    monkeypatch.setenv("WORKBENCH_ENABLED", "false")
    app = create_app(Settings())
    app.dependency_overrides[get_web_current_user] = lambda: principal(A)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        assert (await http.get("/api/workbench/sessions")).status_code == 404


async def test_prefs_flow_into_new_sessions(make_client):
    http = make_client(A)
    r = await http.get("/api/workbench/prefs")
    assert r.status_code == 200 and r.json()["approval_policy"] == "on-request"
    bindings = r.json()["role_models"]
    assert len({r["ai_role"] for r in bindings}) == len(bindings) == 6
    assert all(r["provider"] == "kimi" and r["model"] == "kimi-k3" for r in bindings)
    assert all(
        set(r) == {"provider", "model", "ai_role", "role_version"} for r in bindings
    )
    for bad in ({"model": "not-enabled"}, {"role_models": bindings}):
        assert (await http.put("/api/workbench/prefs", json=bad)).status_code == 422
    r = await http.put(
        "/api/workbench/prefs",
        json=preference_request(r.json(), approval_policy="never"),
    )
    assert r.status_code == 200 and r.json()["preferences"]["model"] == "kimi-k3"
    saved = r.json()["preferences"]
    for policy in ("on-failure", "yolo"):
        r = await http.put(
            "/api/workbench/prefs",
            json=preference_request(saved, approval_policy=policy),
        )
        assert r.status_code == 422
    _env, _sb, sid = await bootstrap(http)
    view = (await http.get(f"/api/workbench/sessions/{sid}")).json()
    # New sessions freeze the native policy on the server. They must not
    # inherit a legacy set of settings supplied by the browser.
    assert "thread_settings" not in view["session"]
    prefs = (await http.get("/api/workbench/prefs")).json()
    assert (prefs["approval_policy"], prefs["model"]) == ("never", "kimi-k3")
    forged = await http.post(
        "/api/workbench/sessions",
        json={
            "kind": "work",
            "project_id": view["session"]["project_id"],
            "thread_settings": {
                "approvalPolicy": "never",
                "sandbox": "workspace-write",
                "model": "kimi-k3",
            },
        },
    )
    assert forged.status_code == 422


async def test_credentials_never_echo_the_key(make_client, db):  # noqa: F811
    from cryptography.fernet import Fernet

    from app.interfaces.endpoints.workbench_routes import credential_cipher

    http = make_client(A)
    r = await http.post(
        "/api/workbench/credentials",
        json={
            "operation": str(uuid.uuid4()),
            "connection_name": "fixture",
            "model_names": ["kimi-k3"],
            "provider": "kimi",
            "api_key": "sk-test-1234567890abcd",
        },
    )
    assert r.status_code == 503 and r.json()["code"] == "credential_store_unconfigured"

    key = Fernet.generate_key()
    http._transport.app.dependency_overrides[credential_cipher] = lambda: Fernet(key)  # type: ignore[attr-defined]
    r = await http.post(
        "/api/workbench/credentials",
        json={
            "operation": str(uuid.uuid4()),
            "connection_name": "fixture",
            "model_names": ["kimi-k3"],
            "provider": "kimi",
            "api_key": "sk-test-1234567890abcd",
        },
    )
    assert r.status_code == 201
    body = r.json()
    assert "sk-test" not in r.text and "api_key" not in body
    cid = body["id"]
    listed = (await http.get("/api/workbench/credentials")).json()["credentials"]
    assert listed[0]["hint"] == "abcd"
    assert [c["status"] for c in listed] == ["active"] and "ciphertext" not in listed[0]
    async with db() as s:
        stored = (
            await s.execute(
                text("select ciphertext from workbench_credentials where id = :i"),
                {"i": cid},
            )
        ).scalar_one()
    assert (
        "sk-test" not in stored
        and Fernet(key).decrypt(stored.encode()) == b"sk-test-1234567890abcd"
    )

    # 同一个 app 对象的身份覆盖是全局的：先换成 B 试撤销，再换回 A
    url = f"/api/workbench/credentials/{cid}"
    view = (await http.get(url + "/impact")).json()
    decision = dict(
        operation=str(uuid.uuid4()), revision=view["revision"], basis=view["basis"]
    )
    other = make_client(B)
    assert (await other.post(url + "/disable", json=decision)).status_code == 404
    http = make_client(A)
    assert (await http.post(url + "/disable", json=decision)).status_code == 200
    assert (await http.post(url + "/disable", json=decision)).status_code == 409
    assert (
        await http.post(
            url + "/disable", json=dict(decision, operation=str(uuid.uuid4()))
        )
    ).status_code == 404
    listed = (await http.get("/api/workbench/credentials")).json()["credentials"]
    assert listed[0]["status"] == "revoked"


async def test_credentials_take_a_public_https_base_url_only(make_client, db):  # noqa: F811
    from cryptography.fernet import Fernet

    from app.interfaces.endpoints.workbench_routes import credential_cipher

    http = make_client(A)
    http._transport.app.dependency_overrides[credential_cipher] = lambda: Fernet(
        Fernet.generate_key()
    )  # type: ignore[attr-defined]
    for bad in (
        "http://api.example.com/v1",
        "https://localhost/v1",
        "https://10.0.0.8/v1",
    ):
        r = await http.post(
            "/api/workbench/credentials",
            json={
                "operation": str(uuid.uuid4()),
                "connection_name": "fixture",
                "model_names": ["kimi-k3"],
                "provider": "kimi",
                "api_key": "sk-test-1234567890abcd",
                "base_url": bad,
            },
        )
        assert r.status_code == 422, bad
    r = await http.post(
        "/api/workbench/credentials",
        json={
            "operation": str(uuid.uuid4()),
            "connection_name": "fixture",
            "model_names": ["kimi-k3"],
            "provider": "kimi",
            "api_key": "sk-test-1234567890abcd",
            "base_url": "https://proxy.example.com/openai/v1/",
        },
    )
    assert r.status_code == 201 and r.json()["action"] == "create"
    listed = (await http.get("/api/workbench/credentials")).json()["credentials"]
    assert listed[0]["base_url"] == "https://proxy.example.com/openai/v1"
    r = await http.post(
        "/api/workbench/credentials",
        json={
            "operation": str(uuid.uuid4()),
            "connection_name": "fixture",
            "model_names": ["kimi-k3"],
            "provider": "kimi",
            "api_key": "sk-test-1234567890abcd",
            "base_url": "",
        },
    )
    assert r.status_code == 201
    assert (await http.get("/api/workbench/credentials")).json()["credentials"][0][
        "base_url"
    ] is None


async def test_parallel_preference_saves_have_one_owner_receipt(make_client):
    import asyncio

    http = make_client(A)
    url = "/api/workbench/prefs"
    initial = (await http.get(url)).json()
    changes = [
        preference_request(initial, approval_policy=p) for p in ("never", "untrusted")
    ]
    results = await asyncio.gather(*(http.put(url, json=c) for c in changes))
    assert sorted(r.status_code for r in results) == [200, 409]
    current = (await http.get(url)).json()
    assert current["revision"] == initial["revision"] + 1
    for change, response in zip(changes, results, strict=True):
        receipt = await http.get(url + "/receipts/" + change["operation"])
        if response.status_code == 200:
            assert receipt.json() == response.json()["receipt"]
            assert (
                current["approval_policy"]
                == change["approval_policy"]
                == receipt.json()["approval_policy"]
            )
        else:
            assert receipt.status_code == 404
    other = make_client(B)
    for change in changes:
        assert (
            await other.get(url + "/receipts/" + change["operation"])
        ).status_code == 404


async def test_retired_settings_cannot_be_written(make_client):
    http = make_client(A)
    path = "/api/workbench/prefs"
    original = (await http.get(path)).json()
    assert "mcp_sources" not in original
    for old in (
        {"mcp_sources": {"knowbase": True}},
        {"mcp_sources": {"records": False}},
        {"model": "kimi-k3"},
    ):
        request = preference_request(original, approval_policy="never", **old)
        assert (await http.put(path, json=request)).status_code == 422
    assert (await http.put(path, json={"approval_policy": "never"})).status_code == 422
    assert (await http.get(path)).json() == original
    for r in (
        await http.get(path + "/reviewer"),
        await http.put(path + "/reviewer", json={"reviewer": None}),
    ):
        assert r.status_code in (404, 405)


async def test_local_link_reports_the_assigned_link_and_token_expiry(make_client, db):  # noqa: F811
    """账 143：网页打开工作台时问后端「配给当前账号的那份本地 link」的编号乙、连没连着、令牌哪天到期。"""
    import base64
    import json as _json

    from cryptography.fernet import Fernet

    from app.infrastructure.workbench.repository import WorkbenchRepository
    from app.interfaces.endpoints.workbench_routes import credential_cipher

    http = make_client(A)
    key = Fernet.generate_key()
    http._transport.app.dependency_overrides[credential_cipher] = lambda: Fernet(key)  # type: ignore[attr-defined]
    empty = (await http.get("/api/workbench/local-link")).json()
    assert (
        empty["assigned"] is None
        and empty["token_expires_at"] is None
        and empty["copied"] is False
    )

    payload = (
        base64.urlsafe_b64encode(_json.dumps({"exp": 1793836800, "sub": "u"}).encode())
        .decode()
        .rstrip("=")
    )
    token = f"eyJhbGciOiJFUzI1NiJ9.{payload}.sig"
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await repo.put_relay_identity(
                A,
                relay_user="u-a",
                agent_token_ciphertext=Fernet(key).encrypt(token.encode()).decode(),
                sandbox_token_ciphertext="s",
            )
            await repo.report_environment(
                owner_actor_id=A,
                name="pc",
                agent_version="0.5.2",
                codex_version="0.155.1",
                roots=[],
                ceiling={},
                device_id="0f8fad5b-d9cb-469f-a165-70867728950e",
                host="DESKTOP-A",
                os="Windows",
            )
    body = (await http.get("/api/workbench/local-link")).json()
    assert body["assigned"]["device_id"] == "0f8fad5b-d9cb-469f-a165-70867728950e"
    assert body["assigned"]["status"] == "online" and body["copied"] is False
    assert body["token_expires_at"].startswith("2026-11-05")
    assert "agent_token_ciphertext" not in _json.dumps(body)
    # 别人看不到
    other = (await make_client(B).get("/api/workbench/local-link")).json()
    assert other["assigned"] is None


async def test_an_offline_computer_can_be_removed_but_a_connected_one_cannot(
    make_client, db
):  # noqa: F811
    """账 179：账 175 合并后旧配对的记录也在列表里；没连着的能移除（只记 removed，不删行），连着的不许。"""
    from app.infrastructure.workbench.repository import WorkbenchRepository

    http = make_client(A)
    env, _sb, _session = await bootstrap(http)
    listed = (await http.get("/api/workbench/environments")).json()["environments"]
    assert [e["id"] for e in listed] == [env]

    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await simulate_presence(repo.session, env, "online")
    busy = await http.delete(f"/api/workbench/environments/{env}")
    assert busy.status_code == 409 and busy.json()["code"] == "machine_still_connected"

    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await simulate_presence(repo.session, env, "offline")
    gone = await http.delete(f"/api/workbench/environments/{env}")
    assert gone.status_code == 200 and gone.json()["removed"] is True
    assert (await http.get("/api/workbench/environments")).json()["environments"] == []
    # 行还在（会话引用它），别人看不见，再移一次是 404
    assert (await http.delete(f"/api/workbench/environments/{env}")).status_code == 404
    assert (
        await make_client(B).delete(f"/api/workbench/environments/{env}")
    ).status_code == 404


async def test_role_binding_is_scoped_to_one_named_connection_and_model(make_client):
    from cryptography.fernet import Fernet

    from app.interfaces.endpoints.workbench_routes import credential_cipher

    http = make_client(A)
    cipher = Fernet(Fernet.generate_key())
    http._transport.app.dependency_overrides[credential_cipher] = lambda: cipher
    pins = []
    for name in ("personal", "project"):
        r = await http.post(
            "/api/workbench/credentials",
            json={
                "operation": str(uuid.uuid4()),
                "provider": "kimi",
                "api_key": "secret-for-" + name,
                "connection_name": name,
                "model_names": ["kimi-k3", "second-model"],
                "base_url": "https://models.example.com/v1",
            },
        )
        assert r.status_code == 201
        pins.append(
            {"provider": "kimi", "credential_id": r.json()["id"], "model": "kimi-k3"}
        )
    url = "/api/workbench/prefs"
    view = (await http.get(url)).json()
    assert len(view["model_options"]) == 4
    pin = pins[1]
    change = preference_request(
        view, role_bindings={"executor": pin}, approval_policy="never"
    )
    saved = await http.put(url, json=change)
    assert saved.status_code == 200
    assert "secret-for" not in saved.text and "https://" not in saved.text
    current = saved.json()["preferences"]
    roles = {b["ai_role"]: b for b in current["role_models"]}
    assert (
        await http.get(url + "/receipts/" + change["operation"])
    ).json() == saved.json()["receipt"]
    assert (await http.put(url, json=change)).status_code == 409
    conflict = preference_request(
        current, role_bindings={"planner": pins[0]}, approval_policy="untrusted"
    )
    denied = await http.put(url, json=conflict)
    assert (
        denied.status_code == 409 and denied.json()["code"] == "role_account_conflict"
    )
    assert (await http.get(url)).json() == current
    assert (
        await http.get(url + "/receipts/" + conflict["operation"])
    ).status_code == 404
    assert roles["executor"]["credential_id"] == pin["credential_id"]
    assert roles["executor"]["connection_name"] == "project"
    assert "credential_id" not in roles["planner"]
    assert (
        await http.put(
            url, json=preference_request(current, role_bindings={"script_author": pin})
        )
    ).status_code == 422
    for bad in ({**pin, "model": "unlisted"}, {**pin, "provider": "other"}):
        assert (
            await http.put(
                url, json=preference_request(current, role_bindings={"executor": bad})
            )
        ).status_code == 409
    other = make_client(B)
    assert (await other.put(url, json=change)).status_code == 409
    assert (await other.get(url)).json()["model_options"] == []
    http = make_client(A)
    target = "/api/workbench/credentials/" + pin["credential_id"]
    impact = (await http.get(target + "/impact")).json()
    assert impact["roles"] == ["executor"]
    decision = dict(
        operation=str(uuid.uuid4()), revision=impact["revision"], basis=impact["basis"]
    )
    assert (await http.post(target + "/disable", json=decision)).status_code == 200
    assert (await http.put(url, json=change)).status_code == 409
    view = (await http.get(url)).json()
    assert all(
        o["credential_id"] != pin["credential_id"] for o in view["model_options"]
    )
    assert (
        next(b for b in view["role_models"] if b["ai_role"] == "executor")[
            "credential_id"
        ]
        == pin["credential_id"]
    )
    reset = await http.put(
        url, json=preference_request(view, role_bindings={"executor": None})
    )
    assert reset.json()["preferences"]["approval_policy"] == "never"
    assert all(
        "credential_id" not in b for b in reset.json()["preferences"]["role_models"]
    )


async def test_first_question_owned_receipt_survives_lost_reply_and_host_acceptance(
    make_client, db, monkeypatch
):
    from unittest.mock import AsyncMock

    from app.application.workbench.session_service import SessionService
    from app.interfaces.endpoints import workbench_routes as routes

    register = AsyncMock()
    wake = AsyncMock()
    monkeypatch.setattr(routes, "ensure_data_session", register)
    monkeypatch.setattr(routes, "knowbase_v2", lambda: None)
    monkeypatch.setattr(routes, "publish_commands_wakeup", wake)
    endpoint = "/api/workbench/turn-requests"
    rid = str(uuid.uuid4())
    data: dict[str, object] = {
        "request_id": rid,
        "kind": "chat",
        "text": "Private first question",
    }
    async with make_client(A) as http:
        await http.seed_sandbox()
        assert (await http.post(endpoint, json=data)).status_code == 422
        assert (await http.get(endpoint + "/" + rid)).status_code == 404
        data["model_choice"] = await turn_preview(http, kind="chat")
        import asyncio

        responses = await asyncio.gather(
            *(http.post(endpoint, json=data) for _ in range(3))
        )
        assert all(r.status_code == 202 for r in responses), responses[0].text
        first = responses[0].json()
        assert all(r.json() == first for r in responses)
        assert (
            first["request_id"] == rid
            and first["status"] == "accepted"
            and first["turn_id"] is None
        )
        assert register.await_count == wake.await_count == 1
        sid = first["session_id"]
        assert (await http.get(endpoint + "/" + rid)).json() == first
        for patch in [
            {"kind": "work"},
            {"project_id": str(uuid.uuid4())},
            {"text": "another question"},
        ]:
            assert (
                await http.post(endpoint, json={**data, **patch})
            ).status_code == 409
        for patch in [
            {"agent_target": "private"},
            {"materials": [{"version": 2}]},
            {"session_id": sid},
        ]:
            assert (
                await http.post(endpoint, json={**data, **patch})
            ).status_code == 422
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                assert (
                    await s.scalar(
                        text(
                            "select count(*) from workbench_sessions where owner_actor_id=:o"
                        ),
                        {"o": A},
                    )
                    == 1
                )
                commands = (
                    (
                        await s.execute(
                            text(
                                "select * from workbench_commands where session_id=:id"
                            ),
                            {"id": sid},
                        )
                    )
                    .mappings()
                    .all()
                )
                assert (
                    len(commands) == 1 and str(commands[0]["id"]) == first["command_id"]
                )
                command = commands[0]
                assert (
                    command["kind"] == "turn.start"
                    and command["agent_target"] == "knowbench.default"
                )
                events = await repo.list_record_events(
                    session_id=sid, types=("turn/requested",)
                )
                assert len(events) == 1 and events[0]["cursor"] == first["cursor"]
                assert (
                    events[0]["payload"]["agent_dispatch"]
                    == command["payload"]["agent_dispatch"]
                )
                assert command["payload"]["agent_dispatch"]["ai_role"] == "interactor"
                await repo.append_event(
                    session_id=sid,
                    kind="turn",
                    event_type="turn/accepted",
                    payload={"turn": {"id": "host-turn"}, "request_id": rid},
                )
        assert (await http.post(endpoint, json=data)).json() == first
        found = await http.get(endpoint + "/" + rid)
        assert (
            found.json()["turn_id"] == "host-turn"
            and found.json()["status"] == "started"
        )
        assert data["text"] not in found.text and "request_digest" not in found.text
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                await repo.append_event(
                    session_id=sid,
                    kind="turn",
                    event_type="turn/completed",
                    payload={"turn": {"id": "other-turn"}},
                )
            assert (await SessionService(repo).lookup_turn(A, rid))[
                "status"
            ] == "started"
            async with repo.transaction():
                await repo.append_event(
                    session_id=sid,
                    kind="turn",
                    event_type="turn/completed",
                    payload={"turn": {"id": "host-turn"}},
                )
        assert (await http.get(endpoint + "/" + rid)).json()["status"] == "finished"
        assert register.await_count == wake.await_count == 1
        newer = (
            await http.post(endpoint, json={**data, "request_id": str(uuid.uuid4())})
        ).json()
        assert newer["session_id"] != sid and newer["command_id"] != first["command_id"]
    async with make_client(B) as peer:
        assert (await peer.get(endpoint + "/" + rid)).status_code == 404
        await peer.seed_sandbox()
        assert (await peer.post(endpoint, json=data)).status_code == 409
        own = (
            await peer.post(
                endpoint,
                json={**data, "model_choice": await turn_preview(peer, kind="chat")},
            )
        ).json()
        assert own["session_id"] != sid and own["command_id"] != first["command_id"]


async def test_first_work_keeps_ownership_and_rejects_changed_entry(make_client, db):
    endpoint = "/api/workbench/turn-requests"
    async with make_client(A) as http:
        env, _, original = await bootstrap(http)
        project = (await http.get("/api/workbench/sessions/" + original)).json()[
            "session"
        ]["project_id"]
        question = {
            "request_id": str(uuid.uuid4()),
            "kind": "work",
            "project_id": project,
            "text": "Review only",
            "model_choice": await turn_preview(http, kind="work", project=project),
        }
        reply = await http.post(endpoint, json=question)
        assert reply.status_code == 202, reply.text
        first = reply.json()
        assert first["project_id"] == project and first["kind"] == "work"
        created = (
            await http.get("/api/workbench/sessions/" + first["session_id"])
        ).json()["session"]
        assert (
            created["environment_id"] == env
            and created["project_root"] == "/home/u/research/proj"
        )
        turn = "/api/workbench/sessions/" + first["session_id"] + "/turns"
        assert (
            await http.post(turn, json={"text": "no proof", "request_id": "old"})
        ).status_code == 422
        follow = await turn_body(
            http, first["session_id"], question["text"], question["request_id"]
        )
        assert (await http.post(turn, json=follow)).status_code == 409
        follow["request_id"] = str(uuid.uuid4())
        follow["expected_revision"] = created["state_version"] + 1
        assert (await http.post(turn, json=follow)).status_code == 409
        follow["expected_revision"] = created["state_version"]
        asked = await http.post(turn, json=follow)
        assert asked.status_code == 202 and asked.json()["entry"] == "followup"
        assert (await http.post(turn, json=follow)).json() == asked.json()
        assert (
            await http.post(
                "/api/workbench/sessions/" + original + "/turns", json=follow
            )
        ).status_code == 409
        chat = {**question, "request_id": str(uuid.uuid4()), "kind": "chat"}
        assert (await http.post(endpoint, json=chat)).status_code == 409
        chat["model_choice"] = await turn_preview(http, kind="chat", project=project)
        first_chat = (await http.post(endpoint, json=chat)).json()
        attached = (
            await http.get("/api/workbench/sessions/" + first_chat["session_id"])
        ).json()["session"]
        assert (
            attached["project_id"] == project
            and attached["project_root"] is None
            and attached["environment_id"] is None
        )
