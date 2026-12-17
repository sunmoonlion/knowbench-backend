"""0022 服务流：工作台这头只搬运——签 role=workbench 令牌连会合点 /service，一问一答；拒绝与错误码照搬成 HTTP。"""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from test_workbench_ledger_db import db as db  # noqa: F401
from test_workbench_routes import make_client as make_client  # noqa: F401
from websockets.asyncio.server import serve

from app.application.workbench.agent_service import (
    AgentBusy,
    AgentOffline,
    AgentOutdated,
    AgentRefused,
    AgentServiceFailed,
    validate_path,
)
from app.application.workbench.tokens import TokenIssuer
from app.bootstrap.workbench import workbench_store
from app.domain.workbench.errors import WorkbenchError
from app.infrastructure.workbench.agent_service_ws import WsAgentService
from app.interfaces.endpoints import workbench_routes as routes
from app.interfaces.endpoints.workbench_routes import agent_service

A = "11111111-1111-1111-1111-111111111111"
B = "22222222-2222-2222-2222-222222222222"


def issuer() -> TokenIssuer:
    from joserfc.jwk import ECKey

    return TokenIssuer(ECKey.generate_key("P-256").as_pem(private=True).decode())


class FakeRelay:
    """只做 /service 这一段：收 hello，按剧本回 reject 或 welcome，再按剧本答那一问。"""

    def __init__(
        self, *, reject: str | None = None, answer: dict[str, Any] | None = None
    ):
        self.reject = reject
        self.answer = answer or {"result": {"ok": True}}
        self.hellos: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any]] = []

    async def handler(self, ws):
        if ws.request.path != "/service":
            await ws.close(code=1008)
            return
        self.hellos.append(json.loads(await ws.recv()))
        if self.reject:
            await ws.send(json.dumps({"type": "reject", "reason": self.reject}))
            await ws.close(code=4001)
            return
        await ws.send(
            json.dumps({"type": "welcome", "conn": "abcd1234", "kind": "service"})
        )
        request = json.loads(await ws.recv())
        self.requests.append(request)
        # 先来一帧不相干的通知，客户端要能跳过
        await ws.send(json.dumps({"jsonrpc": "2.0", "method": "noise"}))
        await ws.send(
            json.dumps({"jsonrpc": "2.0", "id": request["id"], **self.answer})
        )
        await ws.wait_closed()

    async def __aenter__(self):
        self.server = await serve(self.handler, "127.0.0.1", 0)
        self.url = f"ws://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()


def claims_of(token: str) -> dict[str, Any]:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


async def test_client_signs_a_workbench_token_and_returns_the_result():
    async with FakeRelay(answer={"result": {"roots": ["C:\\r"]}}) as relay:
        service = WsAgentService(relay.url, issuer())
        result = await service.call("u-abc", "service/hello")
    assert result == {"roots": ["C:\\r"]}
    hello = relay.hellos[0]
    assert (
        hello["role"] == "workbench"
        and hello["user"] == "u-abc"
        and "codex" not in hello
    )
    claims = claims_of(hello["token"])
    assert (
        claims["aud"] == "relay"
        and claims["sub"] == "u-abc"
        and claims["role"] == "workbench"
    )
    assert claims["exp"] - claims["iat"] == 600
    assert relay.requests[0] == {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "service/hello",
        "params": {},
    }


@pytest.mark.parametrize(
    "reason,exc",
    [
        ("agent offline", AgentOffline),
        ("agent has no service channel", AgentOutdated),
        ("too many service streams", AgentBusy),
        ("bad token", AgentServiceFailed),
    ],
)
async def test_relay_rejections_become_the_right_errors(reason, exc):
    async with FakeRelay(reject=reason) as relay:
        with pytest.raises(exc):
            await WsAgentService(relay.url, issuer()).call("u-abc", "service/hello")


async def test_agent_errors_keep_their_code():
    async with FakeRelay(
        answer={"error": {"code": -32010, "message": "outside"}}
    ) as relay:
        with pytest.raises(AgentRefused) as caught:
            await WsAgentService(relay.url, issuer()).call(
                "u-abc", "fs/readFile", {"path": "x"}
            )
    assert caught.value.code == "outside_whitelist" and caught.value.http_status == 403
    async with FakeRelay(answer={"error": {"code": -32099, "message": "odd"}}) as relay:
        with pytest.raises(AgentRefused) as caught:
            await WsAgentService(relay.url, issuer()).call(
                "u-abc", "fs/readFile", {"path": "x"}
            )
    assert caught.value.code == "agent_refused" and caught.value.http_status == 502


async def test_unreachable_relay_is_a_502():
    with pytest.raises(AgentServiceFailed):
        await WsAgentService("ws://127.0.0.1:9", issuer()).call(
            "u-abc", "service/hello"
        )


def test_remote_clone_only_accepts_one_time_credentials():
    assert routes.RemoteCloneAuth(token="once").model_dump(exclude_none=True) == {
        "token": "once"
    }
    for remember in (True, False, None):
        with pytest.raises(ValidationError, match="extra_forbidden"):
            routes.RemoteCloneAuth.model_validate(
                {"token": "once", "remember": remember}
            )


async def test_remote_file_requires_a_version_even_for_a_single_block(monkeypatch):
    block = {"content": "YQ==", "size": 1, "eof": True}
    ask = AsyncMock(return_value=block)
    monkeypatch.setattr(routes, "_ask_agent", ask)
    for revision in (None, "bad"):
        if revision is not None:
            block["version"] = revision
        with pytest.raises(routes.AppException) as err:
            await routes.remote_file(A, "file", 0, 1, None)
        assert err.value.status_code == 502
    block["version"] = "a" * 64
    assert await routes.remote_file(A, "file", 0, 1, None) == block
    with pytest.raises(routes.AppException) as changed:
        await routes.remote_file(A, "file", 0, 1, "b" * 64)
    assert changed.value.status_code == 409


def test_path_validation():
    assert validate_path("C:\\Users\\me\\文件.md") == "C:\\Users\\me\\文件.md"
    for bad in ("", "  ", "a\x00b", "a\nb", "x" * 1025):
        with pytest.raises(WorkbenchError):
            validate_path(bad)


# ---------------- 路由：归属、配对、透传、参数 ----------------
class FakeService:
    def __init__(
        self, result: dict[str, Any] | None = None, raise_: Exception | None = None
    ):
        self.result = result or {"ok": True}
        self.raise_ = raise_
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.waits: list[float | None] = []

    async def call(self, relay_user, method, params=None, *, wait_seconds=None):
        self.calls.append((relay_user, method, params))
        self.waits.append(wait_seconds)
        if self.raise_:
            raise self.raise_
        return self.result


async def paired_environment(http, db, owner: str, *, relay_user: str = "u-aaa") -> str:  # noqa: F811
    r = await http.post(
        "/api/workbench/environments", json={"name": "laptop", "roots": ["C:\\r"]}
    )
    assert r.status_code == 201, r.text
    async with db() as s:
        repo = workbench_store(s)
        async with repo.transaction():
            await s.execute(
                text(
                    "update workbench_environments set device_id='device-a' where id=:id"
                ),
                {"id": r.json()["environment_id"]},
            )
            await repo.put_relay_identity(
                owner,
                relay_user=relay_user,
                agent_token_ciphertext="a",
                sandbox_token_ciphertext="s",
            )
    return r.json()["environment_id"]


def use(http, service):
    http._transport.app.dependency_overrides[agent_service] = lambda: service  # type: ignore[attr-defined]


async def test_service_hello_passes_through_and_checks_ownership(make_client, db):  # noqa: F811
    async with make_client(A) as http:
        env = await paired_environment(http, db, A)
        fake = FakeService({"roots": ["C:\\r"], "capabilities": ["service-v1"]})
        use(http, fake)
        r = await http.get(f"/api/workbench/environments/{env}/service")
        assert r.status_code == 200 and r.json()["roots"] == ["C:\\r"]
        assert fake.calls[-1] == ("u-aaa", "service/hello", {"device_id": "device-a"})
        before = len(fake.calls)
    # 别人的电脑：404，也不去问代理
    async with make_client(B) as other:
        use(other, fake)
        r = await other.get(f"/api/workbench/environments/{env}/service")
        assert r.status_code == 404 and len(fake.calls) == before


async def test_local_ticket_is_signed_for_the_owner_only(make_client, db):  # noqa: F811
    from app.interfaces.endpoints.workbench_routes import token_issuer

    signer = issuer()
    async with make_client(A) as http:
        env = await paired_environment(http, db, A, relay_user="u-abc")
        # 没签名私钥：没有票
        r = await http.get(f"/api/workbench/environments/{env}/local-ticket")
        assert r.status_code == 503 and r.json()["code"] == "agent_service_unconfigured"
        http._transport.app.dependency_overrides[token_issuer] = lambda: signer  # type: ignore[attr-defined]
        r = await http.get(f"/api/workbench/environments/{env}/local-ticket")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["relay_user"] == "u-abc"
        claims = claims_of(body["ticket"])
        assert claims["device_id"] == body["device_id"] == "device-a"
        assert claims["aud"] == "local-agent" and claims["sub"] == "u-abc"
        assert (
            claims["exp"] - claims["iat"] == 600 and body["expires_at"] == claims["exp"]
        )
        assert "role" not in claims
    async with make_client(B) as other:
        other._transport.app.dependency_overrides[token_issuer] = lambda: signer  # type: ignore[attr-defined]
        r = await other.get(f"/api/workbench/environments/{env}/local-ticket")
        assert r.status_code == 404
        # 自己的电脑但还没配对过
        r = await other.post("/api/workbench/environments", json={"name": "pc-b"})
        r = await other.get(
            f"/api/workbench/environments/{r.json()['environment_id']}/local-ticket"
        )
        assert r.status_code == 503 and r.json()["code"] == "agent_offline"


async def test_routes_without_pairing_or_configuration(make_client, db):  # noqa: F811
    async with make_client(A) as http:
        r = await http.post("/api/workbench/environments", json={"name": "laptop"})
        env = r.json()["environment_id"]
        # 没配会合点与私钥：这条路不存在
        r = await http.get(f"/api/workbench/environments/{env}/service")
        assert r.status_code == 503 and r.json()["code"] == "agent_service_unconfigured"
        # 配了，但这个账号没配对过
        fake = FakeService()
        use(http, fake)
        r = await http.get(f"/api/workbench/environments/{env}/service")
        assert (
            r.status_code == 503
            and r.json()["code"] == "agent_offline"
            and fake.calls == []
        )


async def test_routes_translate_agent_refusals(make_client, db):  # noqa: F811
    async with make_client(A) as http:
        env = await paired_environment(http, db, A)
        for exc, status, code in [
            (AgentRefused(-32010, "outside"), 403, "outside_whitelist"),
            (AgentRefused(-32011, "big"), 413, "too_large"),
            (AgentRefused(-32014, "no"), 403, "local_denied"),
            (AgentRefused(-32016, "wrong device"), 409, "machine_not_connected"),
            (AgentRefused(-32015, "changed"), 409, "file_changed"),
            (AgentOutdated("old"), 409, "agent_outdated"),
            (AgentOffline("off"), 503, "agent_offline"),
        ]:
            use(http, FakeService(raise_=exc))
            r = await http.get(f"/api/workbench/environments/{env}/service")
            assert (r.status_code, r.json()["code"]) == (status, code)


async def test_remote_files_pass_through_for_the_owner_only(make_client, db):  # noqa: F811
    """账 165：远程登录 link 的电脑看文件，经服务流转给本地 link；别人的电脑 404、不去问。"""
    async with make_client(A) as http:
        env = await paired_environment(http, db, A)
        fake = FakeService(
            {"entries": [{"name": "a.md", "type": "file"}], "truncated": False}
        )
        use(http, fake)
        base = f"/api/workbench/environments/{env}/remote"
        r = await http.get(f"{base}/fs/dir", params={"path": "C:\\r"})
        assert r.status_code == 200 and r.json()["entries"][0]["name"] == "a.md"
        assert fake.calls[-1] == (
            "u-aaa",
            "fs/readDirectory",
            {"path": "C:\\r", "device_id": "device-a"},
        )
        await http.get(f"{base}/fs/meta", params={"path": "C:\\r\\a.md"})
        assert fake.calls[-1][1:] == (
            "fs/getMetadata",
            {"path": "C:\\r\\a.md", "device_id": "device-a"},
        )
        source = {"path": "C:\\r\\a.md"}
        prior = len(fake.calls)
        for bad in ({"offset": 5}, {"offset": 5, "version": "x"}):
            r = await http.get(f"{base}/fs/file", params={**source, **bad})
            assert r.status_code == 422 and len(fake.calls) == prior
        fake.result = {"content": "YWI=", "eof": True, "size": 2}
        r = await http.get(f"{base}/fs/file", params=source)
        assert r.status_code == 502 and "content" not in r.json()
        fake.result = {
            "content": "YWI=",
            "eof": False,
            "size": 7,
            "version": "a" * 64,
            "unrelated": "not for client",
        }
        r = await http.get(f"{base}/fs/file", params=source)
        assert r.status_code == 200 and "unrelated" not in r.json()
        params = {**source, "offset": 2, "version": r.json()["version"]}
        fake.result.update(content="Y2RlZmc=", eof=True)
        r = await http.get(f"{base}/fs/file", params=params)
        assert r.status_code == 200 and r.json()["content"] == "Y2RlZmc="
        assert fake.calls[-1] == (
            "u-aaa",
            "fs/readFile",
            {**params, "length": 512 * 1024, "device_id": "device-a"},
        )
        for version in ("b" * 64, None):
            fake.result["version"] = version
            r = await http.get(f"{base}/fs/file", params=params)
            assert r.status_code == 409 and "content" not in r.json()
        r = await http.get(
            f"{base}/fs/file", params={"path": "x", "length": 512 * 1024 + 1}
        )
        assert r.status_code == 422
        before = len(fake.calls)
    async with make_client(B) as other:
        use(other, fake)
        r = await other.get(
            f"/api/workbench/environments/{env}/remote/fs/dir", params={"path": "C:\\r"}
        )
        assert r.status_code == 404 and len(fake.calls) == before


async def test_remote_calls_go_only_to_the_computer_connected_now(make_client, db):  # noqa: F811
    """选的这台此刻没连着（连着的是另一台的本地 link）：不转，回 409（Fable 评审 P2-11）。"""
    async with make_client(A) as http:
        env = await paired_environment(http, db, A)
        async with db() as s:
            repo = workbench_store(s)
            async with repo.transaction():
                await repo.set_environment_status(env, "offline")
        fake = FakeService({"entries": [], "truncated": False})
        use(http, fake)
        r = await http.get(
            f"/api/workbench/environments/{env}/remote/fs/dir", params={"path": "C:\\r"}
        )
        assert (r.status_code, r.json()["code"]) == (409, "machine_not_connected")
        assert fake.calls == []


async def directory_request(http, db):  # noqa: F811
    env = await paired_environment(http, db, A)
    async with db() as session:
        await session.execute(
            text(
                "update workbench_environments set device_id='device-08' where id=:id"
            ),
            {"id": env},
        )
        await session.commit()
    result = await http.post(
        "/api/workbench/projects",
        json={"title": "目录联验", "request_id": str(uuid.uuid4())},
    )
    assert result.status_code == 201
    return env, {
        "project_id": result.json()["id"],
        "request_id": str(uuid.uuid4()),
        "device_id": "device-08",
        "path": "C:\\r\\new",
    }


async def test_remote_projects_folder_and_clone(make_client, db):  # noqa: F811
    """远程和回环先验设备和项目。失联后只查回执。远程令牌不落盘。"""
    from app.application.workbench.agent_service import CLONE_TIMEOUT_SECONDS

    async with make_client(A) as http:
        env, scope = await directory_request(http, db)
        base = f"/api/workbench/environments/{env}/remote/projects"
        query = {**scope, "operation": "folder"}
        fake = FakeService({**query, "created": True, "untrusted": "discard"})
        use(http, fake)
        r = await http.post(
            f"/api/workbench/environments/{env}/projects/check", json=query
        )
        assert r.json() == query and not fake.calls
        r = await http.post(f"{base}/folder", json=scope)
        assert r.status_code == 200 and r.json() == {**query, "created": True}
        assert fake.calls[-1][1:] == ("projects/folder", scope)
        assert fake.waits[-1] is None
        assert (await http.post(f"{base}/receipt", json=query)).json() == r.json()
        assert fake.calls[-1][1:] == ("projects/receipt", query)
        without_id = {k: v for k, v in query.items() if k != "request_id"}
        found = await http.post(f"{base}/receipt", json=without_id)
        assert found.status_code == 200 and found.json() == r.json()
        assert fake.calls[-1][1:] == ("projects/receipt", without_id)
        count = len(fake.calls)
        assert (
            await http.post(
                f"{base}/folder",
                json={k: v for k, v in scope.items() if k != "request_id"},
            )
        ).status_code == 422
        assert len(fake.calls) == count
        use(http, FakeService(raise_=AgentRefused(-32020, "auth_required")))
        clone = {**scope, "path": "C:\\r\\b", "request_id": str(uuid.uuid4())}
        r = await http.post(
            f"{base}/clone", json={**clone, "url": "https://github.com/a/b"}
        )
        assert (r.status_code, r.json()["code"]) == (401, "auth_required")
        clone["request_id"] = str(uuid.uuid4())
        fake = FakeService({**clone, "operation": "clone", "branch": "main"})
        use(http, fake)
        r = await http.post(
            f"{base}/clone",
            json={
                **clone,
                "url": "https://github.com/a/b",
                "auth": {"token": "ghp_secret", "remember": True},
            },
        )
        assert r.status_code == 422 and "ghp_secret" not in r.text
        assert not fake.calls
        r = await http.post(
            f"{base}/clone",
            json={
                **clone,
                "url": "https://github.com/a/b",
                "auth": {"token": "ghp_secret"},
            },
        )
        assert r.status_code == 200 and "ghp_secret" not in r.text
        assert fake.calls[-1][1:] == (
            "projects/clone",
            {
                **clone,
                "url": "https://github.com/a/b",
                "auth": {"token": "ghp_secret"},
            },
        )
        assert fake.waits[-1] == CLONE_TIMEOUT_SECONDS
        use(http, FakeService(raise_=AgentRefused(-32020, "something new")))
        r = await http.post(
            f"{base}/folder", json={**scope, "request_id": str(uuid.uuid4())}
        )
        assert (r.status_code, r.json()["code"]) == (502, "project_failed")
        r = await http.post(f"{base}/folder", json={**scope, "extra": 1})
        assert r.status_code == 422


async def test_directory_requests_are_bound_to_owner_device_project_and_roots(
    make_client, db
):  # noqa: F811
    async with make_client(A) as http:
        env, scope = await directory_request(http, db)
        base = f"/api/workbench/environments/{env}/remote/projects"
        fake = FakeService()
        use(http, fake)
        for fields, status in [
            ({"path": scope["path"]}, 422),
            ({**scope, "device_id": "different"}, 409),
            ({**scope, "project_id": str(uuid.uuid4())}, 404),
            ({**scope, "path": "C:\\another\\file"}, 400),
            ({**scope, "path": "C:\\r\\..\\outside"}, 400),
        ]:
            r = await http.post(f"{base}/folder", json=fields)
            assert r.status_code == status, (fields, r.text)
            if fields["path"] == "C:\\another\\file":
                assert r.json()["code"] == "root_outside_whitelist"
        async with db() as session:
            await session.execute(
                text(
                    """update workbench_environments set ceiling='{"sandbox":"read-only"}' where id=:id"""
                ),
                {"id": env},
            )
            await session.commit()
        assert (await http.post(f"{base}/folder", json=scope)).status_code == 403
        assert not fake.calls
    async with make_client(B) as other:
        use(other, fake)
        assert (
            await other.post(f"{base}/receipt", json={**scope, "operation": "folder"})
        ).status_code == 404
        assert not fake.calls


async def test_directory_acknowledgement_needs_exact_scope_and_current_permission(
    make_client, db
):  # noqa: F811
    async with make_client(A) as http:
        env, scope = await directory_request(http, db)
        base = f"/api/workbench/environments/{env}/remote/projects"
        reply = {**scope, "operation": "folder", "created": True}
        for wrong in (
            {"path": "C:\\r\\wrong"},
            {"request_id": str(uuid.uuid4())},
            {"device_id": "other"},
            {"created": "yes"},
        ):
            use(http, FakeService({**reply, **wrong}))
            assert (
                await http.post(
                    f"{base}/receipt", json={**scope, "operation": "folder"}
                )
            ).status_code == 502

        class Withdraw(FakeService):
            async def call(self, *args, **kwargs):
                async with db() as session:
                    await session.execute(
                        text(
                            "update workbench_environments set status='offline' where id=:id"
                        ),
                        {"id": env},
                    )
                    await session.commit()
                return await super().call(*args, **kwargs)

        fake = Withdraw(reply)
        use(http, fake)
        assert (await http.post(f"{base}/folder", json=scope)).status_code == 409
        assert (
            await http.post(f"{base}/receipt", json={**scope, "operation": "folder"})
        ).status_code == 409
        assert len(fake.calls) == 1
        async with db() as session:
            assert not (
                await session.execute(
                    text("select environment_id from workbench_projects where id=:id"),
                    {"id": scope["project_id"]},
                )
            ).scalar_one()


def test_uuid_fixture_values_are_valid():
    uuid.UUID(A), uuid.UUID(B)
    assert asyncio.iscoroutinefunction(WsAgentService.call)
