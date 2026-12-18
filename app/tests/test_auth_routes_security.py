from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from starlette.routing import Route

import app.interfaces.http.admin.auth as admin_auth
import app.interfaces.http.middleware.auth as auth_middleware
import app.interfaces.http.web.auth as web_auth
from app.domain.security import BrowserSession, Principal
from app.domain.security.staff_policy import APP, VERSION
from app.main import app, settings

OPS = f"{APP}.operations"
OTHER = f"{APP}.audit"


class FakeAuthService:
    def __init__(
        self, sessions: dict[str, BrowserSession], logout_url: str | None = None
    ) -> None:
        self.sessions = sessions
        self.deleted: list[str | None] = []
        self.logout_url = logout_url

    async def get_browser_session(
        self, session_id: str | None
    ) -> BrowserSession | None:
        return self.sessions.get(session_id or "")

    def validate_csrf(
        self,
        *,
        session: BrowserSession,
        method: str,
        origin: str | None,
        csrf_token: str | None,
    ) -> None:
        profile = settings.browser_profile(session.principal.surface)  # type: ignore[arg-type]
        if method not in {"GET", "HEAD", "OPTIONS"} and (
            origin not in profile.frontend_origins or csrf_token != session.csrf_token
        ):
            from app.application.errors.exceptions import ForbiddenError

            raise ForbiddenError("CSRF validation failed")

    @staticmethod
    def require_scopes(
        principal: Principal, required: set[str] | frozenset[str]
    ) -> None:
        if not principal.has_scopes(required):
            from app.application.errors.exceptions import ForbiddenError

            raise ForbiddenError("Required scope missing")

    async def delete_session(self, session_id: str | None) -> None:
        self.deleted.append(session_id)

    async def end_session(self, session_id: str | None) -> str | None:
        self.deleted.append(session_id)
        return self.logout_url


def session(surface: str, *scopes: str) -> BrowserSession:
    now = datetime.now(UTC)
    profile = settings.browser_profile(surface)  # type: ignore[arg-type]
    return BrowserSession(
        principal=Principal(
            actor_type="user",
            subject="user-123",
            issuer="https://identity.example.test",
            app="knowbench",
            surface=surface,  # type: ignore[arg-type]
            audience=profile.client_id or f"{surface}-client",
            actor_id=uuid.UUID("00000000-0000-4000-8000-000000000001"),
            display_name="Test User",
            email="user@example.test",
            roles=("editor",),
            scopes=frozenset(scopes),
            authenticated_at=now,
            expires_at=now + timedelta(minutes=10),
            policy_version=profile.policy_version,
        ),
        csrf_token="csrf-token-with-at-least-thirty-two-characters",
    )


@pytest.mark.asyncio
async def test_admin_and_web_me_use_distinct_cookies_and_minimal_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_admin = FakeAuthService({"admin-session": session("admin", "knowbench:admin")})
    fake_web = FakeAuthService({"web-session": session("web", "profile:read")})
    monkeypatch.setattr(auth_middleware, "admin_auth_service", fake_admin)
    monkeypatch.setattr(auth_middleware, "web_auth_service", fake_web)
    monkeypatch.setattr(admin_auth, "auth_service", fake_admin)
    monkeypatch.setattr(web_auth, "auth_service", fake_web)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        assert (await client.get("/api/auth/admin/me")).status_code == 401
        client.cookies.set("sunmoonai_knowbench_admin_sid", "admin-session")
        assert (await client.get("/api/auth/admin/me")).status_code == 403

        async def no_jobs(browser, settings, **kwargs):
            return ()

        monkeypatch.setattr(auth_middleware, "live_staff", no_jobs)
        admin_response = await client.get("/api/auth/admin/me")
        assert admin_response.json()["user"]["roles"] == []
        assert admin_response.json()["user"]["scopes"] == []
        assert admin_response.status_code == 200
        assert admin_response.json()["user"]["surface"] == "admin"

        # An Admin cookie must not authorize the Web surface.
        assert (await client.get("/api/auth/web/me")).status_code == 401
        client.cookies.set("sunmoonai_knowbench_web_sid", "web-session")
        web_response = await client.get("/api/auth/web/me")
        assert web_response.status_code == 200
        assert web_response.json()["user"]["surface"] == "web"
        rendered = str(web_response.json())
        assert "subject" not in rendered
        assert "audience" not in rendered
        assert "access_token" not in rendered
        assert "id_token" not in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("legacy", "choice", "current", "version", "expected"),
    [
        ("admin", None, (), VERSION, 403),
        ("operator", None, (), VERSION, 403),
        ("editor", None, (), VERSION, 403),
        (None, None, (), VERSION, 403),
        (OPS, None, (OPS,), VERSION, 403),
        ("admin", OPS, (OPS,), "expired", 403),
        ("admin", OPS, (), VERSION, 403),
        ("admin", OTHER, (OPS, OTHER), VERSION, 403),
        (None, OPS, (OPS, OTHER), VERSION, 503),
    ],
)
async def test_only_current_selected_job_can_enqueue_ping(
    monkeypatch, legacy, choice, current, version, expected
):
    base = session("admin", f"{APP}:admin")
    principal = base.principal.model_copy(update={"roles": (legacy,) if legacy else ()})
    stored = base.model_copy(
        update={
            "principal": principal,
            "selected_job": choice,
            "staff_version": version,
        }
    )
    monkeypatch.setattr(
        auth_middleware, "admin_auth_service", FakeAuthService({"s": stored})
    )

    async def cleared(sid, session, role):
        assert role is None
        return session.model_copy(update={"selected_job": None, "staff_version": None})

    monkeypatch.setattr(auth_middleware, "store_selection", cleared)

    async def refresh(browser, settings, **kwargs):
        return current

    monkeypatch.setattr(auth_middleware, "live_staff", refresh)
    profile = settings.browser_profile("admin")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        client.cookies.set(profile.session_cookie_name, "s")
        choices = await client.get("/api/auth/admin/staff")
        assert choices.status_code == 200
        assert choices.json() == {
            "csrf_token": base.csrf_token,
            "assigned": list(current),
            "current": choice if choice in current and version == VERSION else None,
            "version": VERSION,
        }
        response = await client.post(
            "/api/admin/v1/diagnostics/tasks/ping",
            headers={
                "Origin": profile.frontend_origins[0],
                "X-CSRF-Token": base.csrf_token,
            },
        )
    # 通过岗位检查后，隔离测试中未配置的任务队列返回 503。
    assert response.status_code == expected, response.text


def test_admin_has_no_signup_and_web_has_signup_and_continue() -> None:
    paths = {route.path for route in app.routes if isinstance(route, Route)}
    assert "/api/auth/admin/signup" not in paths
    assert "/api/auth/web/signup" in paths
    assert "/api/auth/web/continue" in paths


@pytest.mark.asyncio
async def test_logout_is_post_only_and_surface_csrf_protected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeAuthService({"member": session("web", "profile:read")})
    monkeypatch.setattr(auth_middleware, "web_auth_service", fake)
    monkeypatch.setattr(web_auth, "auth_service", fake)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        client.cookies.set("sunmoonai_knowbench_web_sid", "member")
        assert (await client.get("/api/auth/web/logout")).status_code == 405
        assert (await client.post("/api/auth/web/logout")).status_code == 403
        allowed = await client.post(
            "/api/auth/web/logout",
            headers={
                "Origin": "http://localhost:3000",
                "X-CSRF-Token": "csrf-token-with-at-least-thirty-two-characters",
            },
        )
        assert allowed.status_code == 204
        assert fake.deleted == ["member"]
        assert allowed.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("surface", "cookie", "origin", "module"),
    [
        ("web", "sunmoonai_knowbench_web_sid", "http://localhost:3000", web_auth),
        ("admin", "sunmoonai_knowbench_admin_sid", "http://localhost:5173", admin_auth),
    ],
)
async def test_logout_hands_back_the_provider_logout_url(
    surface: str,
    cookie: str,
    origin: str,
    module: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://identity.example.test/api/logout?client_id=x"
    fake = FakeAuthService({"member": session(surface, "profile:read")}, url)
    monkeypatch.setattr(auth_middleware, f"{surface}_auth_service", fake)
    monkeypatch.setattr(module, "auth_service", fake)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        client.cookies.set(cookie, "member")
        response = await client.post(
            f"/api/auth/{surface}/logout",
            headers={
                "Origin": origin,
                "X-CSRF-Token": "csrf-token-with-at-least-thirty-two-characters",
            },
        )
    assert response.status_code == 200
    assert response.json() == {"logout_url": url}
    assert response.headers["cache-control"] == "no-store"
    assert fake.deleted == ["member"]
    assert cookie in response.headers.get("set-cookie", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["web", "admin"])
async def test_logged_out_returns_to_the_frontend(surface: str) -> None:
    profile = settings.browser_profile(surface)  # type: ignore[arg-type]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        response = await client.get(f"/api/auth/{surface}/logged-out")
    assert response.status_code == 302
    assert response.headers["location"].startswith(profile.frontend_base_url)
    assert response.headers["location"].endswith(profile.default_return_to)
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_health_aliases_are_public_and_equivalent() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        live_responses = [
            await client.get(path) for path in ("/health/live", "/health")
        ]
        ready_responses = [
            await client.get(path)
            for path in ("/health/ready", "/ready", "/api/health")
        ]
    assert all(response.status_code == 200 for response in live_responses)
    assert {str(response.json()) for response in live_responses} == {"{'status': 'ok'}"}
    assert all(response.status_code == 503 for response in ready_responses)
    assert {str(response.json()) for response in ready_responses} == {
        "{'status': 'not_ready'}"
    }
    assert all(
        response.headers["x-content-type-options"] == "nosniff"
        for response in (*live_responses, *ready_responses)
    )


@pytest.mark.asyncio
async def test_unknown_api_returns_stable_error_envelope() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        response = await client.get("/api/not-found")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert response.json()["error"]["operation_id"]
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["status"] == 404
    assert response.json()["code"] == "not_found"
    assert response.json()["instance"] == "/api/not-found"


async def test_staff_operations_does_not_inherit_review_access(monkeypatch):
    from app.infrastructure.storage.postgres import get_db_session

    # The operations job can open the desk but may never read the reviewer queue.
    monkeypatch.setitem(app.dependency_overrides, get_db_session, lambda: object())
    base = session("admin", "knowbench:admin").model_copy(
        update={"selected_job": OPS, "staff_version": VERSION}
    )
    jobs = [OPS]

    async def cleared(sid, session, role):
        assert role is None
        return session.model_copy(update={"selected_job": None, "staff_version": None})

    monkeypatch.setattr(auth_middleware, "store_selection", cleared)

    async def refresh(browser, _, **kwargs):
        return tuple(jobs)

    monkeypatch.setattr(
        auth_middleware, "admin_auth_service", FakeAuthService({"s": base})
    )
    monkeypatch.setattr(
        auth_middleware,
        "_settings",
        settings.model_copy(update={"casdoor_organization": "sunmoon-staff"}),
    )
    monkeypatch.setattr(auth_middleware, "live_staff", refresh)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        client.cookies.set("sunmoonai_knowbench_admin_sid", "s")
        headers = {
            "Origin": settings.browser_profile("admin").frontend_origins[0],
            "X-CSRF-Token": base.csrf_token,
        }
        ping = "/api/admin/v1/diagnostics/tasks/ping"
        assert (await client.post(ping, headers=headers)).status_code == 503
        assert (
            await client.get("/api/admin/v1/method-skill-center/functions")
        ).status_code == 404
        assert (
            await client.get("/api/admin/v1/mcp-requests?queue=mine")
        ).status_code == 403
        operations = "/api/admin/v1/mcp-requests/registry/00000000-0000-4000-8000-000000000001/operations"
        assert (await client.get(operations, params={"revision": 1})).status_code == 403
        assert (
            await client.post(operations + "/labels", headers=headers, json={})
        ).status_code == 403
        jobs[:] = ["knowbench.integration"]
        assert (await client.post(ping, headers=headers)).status_code == 403


@pytest.mark.asyncio
async def test_concurrent_staff_switch_preserves_expiry_and_rejects_stale_form(
    monkeypatch,
    caplog,
):
    import asyncio
    import os
    from pathlib import Path
    from types import SimpleNamespace

    from redis.asyncio import Redis

    from app.infrastructure.storage import staff_session

    host = os.getenv("D02_VALKEY_HOST")
    if not host:
        pytest.skip("Requires isolated D02 Valkey")
    password = await asyncio.to_thread(
        Path(os.environ["D02_VALKEY_PASSWORD_FILE"]).read_text
    )
    connection = Redis(
        host=host,
        password=password.strip(),
        decode_responses=True,
    )
    caplog.set_level("INFO", logger="app.bootstrap.api")
    sid = uuid.uuid4().hex
    profile = settings.browser_profile("admin")
    key = profile.session_key_prefix + sid
    before = session("admin")
    monkeypatch.setattr(
        staff_session, "get_redis", lambda: SimpleNamespace(client=connection)
    )
    monkeypatch.setattr(
        auth_middleware, "admin_auth_service", FakeAuthService({sid: before})
    )

    async def refresh(browser, settings, **kwargs):
        return (OPS, OTHER)

    monkeypatch.setattr(auth_middleware, "live_staff", refresh)
    async with (
        connection,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        assert await connection.set(key, before.model_dump_json(), nx=True, ex=90)
        try:
            expiry = await connection.execute_command("PEXPIRETIME", key)
            client.cookies.set(profile.session_cookie_name, sid)

            async def submit(job, version=VERSION):
                return await client.post(
                    "/api/auth/admin/staff",
                    headers={
                        "Origin": profile.frontend_origins[0],
                        "X-CSRF-Token": before.csrf_token,
                    },
                    json={"role": job, "version": version},
                )

            assert (await submit("other.operations")).status_code == 403
            assert (await submit(OPS, "0" * 64)).status_code == 409
            responses = await asyncio.gather(submit(OPS), submit(OTHER))
            codes = [r.status_code for r in responses]
            assert sorted(codes) == [204, 409]
            assert f"status=204 actor_id={before.principal.actor_id}" in caplog.text
            saved = BrowserSession.model_validate_json(await connection.get(key))
            assert saved.selected_job == (OPS, OTHER)[codes.index(204)]
            assert saved.staff_version == VERSION
            assert saved.csrf_token != before.csrf_token
            assert await connection.execute_command("PEXPIRETIME", key) == expiry
            assert (await submit(OPS)).status_code == 409
            cleared = await asyncio.gather(
                *(staff_session.store_selection(sid, saved, None) for _ in range(4))
            )
            assert all(item == cleared[0] for item in cleared)
            assert cleared[0].csrf_token != saved.csrf_token
            assert cleared[0].selected_job is None
            assert await connection.execute_command("PEXPIRETIME", key) == expiry
            await connection.delete(key)
            assert (await submit(OPS)).status_code == 401
            assert not await connection.exists(key)
        finally:
            await connection.delete(key)
