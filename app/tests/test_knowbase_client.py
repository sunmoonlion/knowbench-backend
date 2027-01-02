"""调 knowbase 的公共底子（knowbase_client）与数据第四版客户端（user-data/v2）：
用户令牌与服务身份两条路、拒绝与不可达。"""

from __future__ import annotations

import httpx
import pytest

from app.application.errors.exceptions import ServiceUnavailableError
from app.infrastructure.external.knowbase_client import KnowbaseRefused
from app.infrastructure.external.knowbase_data_v2 import KnowbaseDataV2

URL = "https://knowbase.internal"
RELATIONS = ("user-data-read", "user-data-output")


def environ(**changes: str) -> dict[str, str]:
    env = {"KNOWBASE_INTERNAL_URL": URL}
    for relation in RELATIONS:
        key = "KNOWBASE_" + relation.upper().replace("-", "_") + "_SERVICE_"
        env |= {
            key + "CLIENT_ID": f"{relation}-client",
            key + "CLIENT_SECRET": "secret",
            key + "SCOPE": f"knowbase:{relation}",
            key
            + "DISCOVERY_URL": "https://casdoor.internal/.well-known/openid-configuration",
            key + "BACKCHANNEL_ENDPOINT": "https://casdoor.internal",
        }
    return env | changes


class FakeOidc:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def exchange_client_credentials(self, **values: str) -> dict[str, object]:
        self.calls.append(values["scope"])
        return {"access_token": f"svc-{values['scope']}", "expires_in": 300}


def client(answer, **env: str) -> tuple[KnowbaseDataV2, list[httpx.Request], FakeOidc]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)

    oidc = FakeOidc()
    return (
        KnowbaseDataV2(
            environ(**env), transport=httpx.MockTransport(handler), oidc_client=oidc
        ),
        seen,
        oidc,
    )


async def test_user_calls_carry_the_user_token():
    kb, seen, oidc = client(lambda r: httpx.Response(200, json={"id": "r1"}))
    assert await kb.resolution("user-tok", "r/../x") == {"id": "r1"}
    request = seen[0]
    assert request.method == "GET"
    assert request.headers["authorization"] == "Bearer user-tok"
    # 编号原样当一段路径，不能拼出别的路径
    assert request.url.raw_path == b"/api/internal/v2/user-data/resolutions/r%2F..%2Fx"
    assert oidc.calls == []  # 用户的事不用服务身份


async def test_service_calls_use_their_own_relation_and_cache_the_token():
    kb, seen, oidc = client(
        lambda r: (
            httpx.Response(204)
            if r.url.path.endswith("/release")
            else httpx.Response(200, json={"revision": 2})
        )
    )
    await kb.refresh("alice", "r1")
    await kb.release_run_grant("g/1")
    assert oidc.calls == ["knowbase:user-data-read"]
    assert seen[0].headers["authorization"] == "Bearer svc-knowbase:user-data-read"
    assert [r.url.raw_path for r in seen] == [
        b"/api/internal/v2/user-data/service/resolutions/r1/refresh?subject=alice",
        b"/api/internal/v2/user-data/run-grants/g%2F1/release",
    ]


async def test_historical_outputs_only_lookup_existing_receipts():
    kb, seen, oidc = client(
        lambda request: httpx.Response(
            200, json={"material_id": "m1", "version_no": 1, "sha256": "a" * 64}
        )
    )
    identity = {
        "beneficiary": "user-123",
        "task_ref": "knowbench:task:t1",
        "run_ref": "t1",
        "name": "成稿.pdf",
    }
    found = await kb.find_output(**identity, require_available=False)
    assert found["material_id"] == "m1"
    [lookup] = seen
    assert dict(lookup.url.params) == identity
    assert (lookup.method, lookup.url.path) == (
        "GET",
        "/api/internal/v2/user-data/outputs/lookup",
    )
    assert lookup.headers["authorization"] == "Bearer svc-knowbase:user-data-output"
    assert oidc.calls == ["knowbase:user-data-output"]


async def test_the_user_asks_for_a_fresh_resolution_with_their_own_token():
    """「传好了，重新查」：凭本人令牌请 knowbase 重解析（形状同服务那条）。"""
    kb, seen, oidc = client(lambda r: httpx.Response(200, json={"revision": 3}))
    assert (await kb.refresh_mine("user-tok", "r1"))["revision"] == 3
    [request] = seen
    assert (request.method, request.url.path) == (
        "POST",
        "/api/internal/v2/user-data/resolutions/r1/refresh",
    )
    assert request.headers["authorization"] == "Bearer user-tok"
    assert oidc.calls == []


async def test_refusals_keep_knowbases_code_and_failures_are_unavailable():
    kb, _, _ = client(
        lambda r: httpx.Response(409, json={"code": "stale", "message": "x"})
    )
    with pytest.raises(KnowbaseRefused) as refused:
        await kb.revise_needs("user-tok", "r1", [])
    assert (refused.value.status, refused.value.code) == (409, "stale")
    kb, _, _ = client(lambda r: httpx.Response(503, json={}))
    with pytest.raises(ServiceUnavailableError) as down:
        await kb.resolution("user-tok", "r1")
    assert down.value.code == "knowbase_unavailable"

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    kb, _, _ = client(unreachable)
    with pytest.raises(ServiceUnavailableError):
        await kb.resolution("user-tok", "r1")
    kb, _, _ = client(lambda r: httpx.Response(204))
    await kb.release_run("knowbench:k1")


@pytest.mark.parametrize("status", [200, 202, 302, 307])
async def test_unconfirmed_release_does_not_close_a_grant(status):
    kb, _, _ = client(lambda r: httpx.Response(status))
    for invoke in [kb.release_run, kb.release_run_grant]:
        with pytest.raises(ServiceUnavailableError):
            await invoke("knowbench:k1")


@pytest.mark.parametrize(
    "env",
    [
        {"KNOWBASE_INTERNAL_URL": ""},
        {"KNOWBASE_INTERNAL_URL": "http://knowbase.internal"},  # 只走 https
    ],
)
async def test_without_a_knowbase_address_nothing_is_sent(env):
    kb, seen, _ = client(lambda r: httpx.Response(200, json={}), **env)
    with pytest.raises(ServiceUnavailableError) as caught:
        await kb.resolution("user-tok", "r1")
    assert caught.value.code == "knowbase_unconfigured" and seen == []


async def test_a_missing_service_relation_is_unconfigured():
    kb, seen, _ = client(
        lambda r: httpx.Response(200, json={}),
        KNOWBASE_USER_DATA_READ_SERVICE_SCOPE="knowbase:something-else",
    )
    with pytest.raises(ServiceUnavailableError) as caught:
        await kb.refresh("alice", "r1")
    assert caught.value.code == "knowbase_unconfigured" and seen == []


class TradingAuth:
    def __init__(self) -> None:
        self.calls: list[tuple[str | None, str]] = []

    async def user_token(self, session_id: str | None, *, audience: str) -> str:
        self.calls.append((session_id, audience))
        return "for-knowbase"


async def test_the_web_dependency_trades_this_sessions_token_when_used(monkeypatch):
    from uuid import uuid4

    from test_workbench_routes import principal

    from app.domain.security import BrowserSession
    from app.interfaces.http.middleware import auth as middleware
    from core.config import Settings

    trading = TradingAuth()
    monkeypatch.setattr(middleware, "web_auth_service", trading)
    monkeypatch.setattr(
        middleware,
        "get_settings",
        lambda: Settings(knowbase_user_audience="knowbase-client"),
    )
    provide = await middleware.get_web_knowbase_token_provider(
        session=BrowserSession(principal=principal(str(uuid4())), csrf_token="s" * 32),
        session_cookie="sid",
    )
    assert trading.calls == []  # 真要用时才换
    assert await provide() == "for-knowbase"
    assert trading.calls == [("sid", "knowbase-client")]
    monkeypatch.setattr(
        middleware, "get_settings", lambda: Settings(knowbase_user_audience="")
    )
    with pytest.raises(ServiceUnavailableError) as caught:
        await provide()
    assert caught.value.code == "knowbase_unconfigured"


async def test_duty_inputs_require_the_owner_conversion_of_the_exact_released_output():
    source = {"material_id": "source", "version_no": 1, "sha256": "a" * 64}
    selected = {**source, "material_id": "copy"}
    data = {
        "material_id": "copy",
        "mine": True,
        "deleted": False,
        "content_origin": "output",
        "provenance": {"converted_from": "source", "converted_version": 1},
    }
    api, seen, _ = client(lambda req: httpx.Response(200, json={"material": data}))
    assert await api.is_converted_output("user-token", selected, source)
    assert seen[-1].url.path.endswith("/materials/copy")
    assert seen[-1].headers["authorization"] == "Bearer user-token"
    data["provenance"]["converted_from"] = "same-hash-different-source"
    assert not await api.is_converted_output("user-token", selected, source)
    assert not await api.is_converted_output(
        "user-token", {**selected, "version_no": 2}, source
    )


async def test_personal_filing_previews_and_receipts_never_send_the_file():
    import json

    kb, seen, oidc = client(lambda r: httpx.Response(200, content=b"null"))
    source = {
        "beneficiary": "alice",
        "incomplete": False,
        "can_retain": True,
        "revision": 2,
        "name": "手稿.md",
    }
    assert await kb.check_delivery(source) is None
    assert await kb.personal_receipt("alice", "case/1") is None
    await kb.save_delivery("case/1", source, b"draft")
    check, receipt, upload = seen
    assert [r.method for r in seen] == ["POST", "GET", "PUT"]
    assert (
        check.url.path.endswith("/personal-filings/check")
        and json.loads(check.content) == source
    )
    assert receipt.url.raw_path.endswith(
        b"/personal-filings/case%2F1?beneficiary=alice"
    )
    assert receipt.content == b""
    assert upload.url.raw_path.split(b"?")[0].endswith(b"/personal-filings/case%2F1")
    assert dict(upload.url.params) == {
        "beneficiary": "alice",
        "incomplete": "false",
        "can_retain": "true",
        "revision": "2",
        "name": "手稿.md",
    }
    assert (
        upload.content == b"draft"
        and upload.headers["content-type"] == "application/octet-stream"
    )
    assert all(
        r.headers["authorization"] == "Bearer svc-knowbase:user-data-output"
        for r in seen
    )
    assert oidc.calls == ["knowbase:user-data-output"]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200),
        httpx.Response(200, content=b"[]"),
        httpx.Response(503),
        httpx.Response(403, json={"code": "unknown"}),
    ],
)
async def test_unreadable_receipt_is_not_permission_to_upload(response):
    kb, seen, _ = client(lambda r: response)
    with pytest.raises(ServiceUnavailableError):
        await kb.personal_receipt("alice", "case")
    assert len(seen) == 1 and seen[0].method == "GET"


@pytest.mark.parametrize("bad", [{"version_no": 0}, {"sha256": ""}, {"holding": {}}])
async def test_preparation_refuses_malformed_or_excess_details(bad):
    row = {
        "material_id": "08179746-2d49-439d-b59f-181b06aa553f",
        "version_no": 1,
        "sha256": "c" * 64,
        "name": "样本",
    }
    kb, seen, oidc = client(lambda _: httpx.Response(200, json=[row, row | bad]))
    with pytest.raises(ServiceUnavailableError):
        await kb.preparation_shelf("user")
    assert len(seen) == 1 and not oidc.calls


async def test_industry_unavailable_preserves_draft_before_sending(monkeypatch):
    from unittest.mock import AsyncMock

    from app.infrastructure.external import knowbase_data_v2 as api

    client = KnowbaseDataV2()
    send = AsyncMock()
    monkeypatch.setattr(client, "_send", send)
    monkeypatch.setattr(api, "classification_client", lambda: None)
    with pytest.raises(KnowbaseRefused) as failure:
        await client.revise_needs(
            "token",
            "resolution",
            [{"industry": "ind_0021", "classification_revision": 3}],
        )
    assert failure.value.code == "classification_pending"
    send.assert_not_called()


@pytest.mark.parametrize(
    "error", [None, "missing", "changed", "bad_type", "other", "empty", "wrong_process"]
)
@pytest.mark.parametrize("renew", [False, True])
async def test_reviewed_grant_receipt_belongs_to_this_request(error, renew):
    import json
    from uuid import uuid4

    from app.domain.edition_request import Reviewed

    reviewed = Reviewed(resolution_id=uuid4(), revision=1)
    expected = reviewed.model_dump(mode="json")
    ref = "exact"
    receipt = dict(
        grant_id="g",
        reviewed=expected,
        ref=ref,
        process="delegation",
        executor_app="knowbench",
        beneficiary="alice",
    )
    if error == "missing":
        del receipt["reviewed"]
    elif error == "changed":
        receipt["reviewed"] = {**expected, "revision": 2}
    elif error == "bad_type":
        receipt["reviewed"] = {**expected, "revision": True}
    elif error == "other":
        receipt["ref"] = "wrong"
    elif error == "empty":
        receipt["grant_id"] = {}
    elif error == "wrong_process":
        receipt["process"] = "platform"
    kb, seen, _ = client(lambda _: httpx.Response(201, json=receipt))
    issue = (
        kb.grant_by_confirmation(
            subject="alice",
            confirmation_id="authorization",
            items=[],
            ref=ref,
            **expected,
        )
        if renew
        else kb.run_grant("user", ref=ref, items=[], reviewed=reviewed)
    )
    if error:
        with pytest.raises(ServiceUnavailableError) as exc:
            await issue
        assert exc.value.code == "grant_unconfirmed"
    else:
        assert await issue == receipt
    [request] = seen
    assert request.method == "POST"
    payload = json.loads(request.content)
    if renew:
        assert {k: payload[k] for k in expected} == expected
    else:
        assert payload["reviewed"] == expected
