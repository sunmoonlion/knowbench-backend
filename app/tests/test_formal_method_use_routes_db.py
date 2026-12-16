"""Browser boundary for real admitted methods; only the remote MCP is synthetic."""


from formal_method_use_support import admitted
from httpx import ASGITransport, AsyncClient
from observed_method_support import observed_method as observed_method
from test_auth_routes_security import FakeAuthService, session
from test_capabilities_db import OWNER, approval
from test_workbench_ledger_db import OTHER
from test_workbench_ledger_db import db as db  # noqa: F401
from test_workbench_routes import principal

from app.bootstrap.api import create_app
from app.domain.workbench.formal_method_calls import (
    FormalMethodCatalogResponse,
    FormalMethodInvocations,
)
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints import capability_routes as routes
from app.interfaces.http.middleware import auth
from core.config import Settings


def application(db, factory):
    app = create_app(Settings())

    async def service():
        async with db() as s:
            yield factory(WorkbenchRepository(s))

    app.dependency_overrides[routes.service] = service
    app.dependency_overrides[routes.method_read_service] = service
    app.dependency_overrides[routes.require_workbench_enabled] = lambda: None
    app.dependency_overrides[auth.get_web_current_user] = lambda: principal(OWNER)
    return app


async def test_session_lists_only_model_entries_and_reads_approved_result(
    db, observed_method
):
    factory, remote, sid, body, frozen, _ = observed_method
    app = application(db, factory)
    base = f"/api/workbench/sessions/{sid}"
    path = base + "/formal-method-calls"
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:
        catalog = await http.get(base + "/formal-methods")
        assert (
            catalog.status_code == 200
            and "no-store" in catalog.headers["cache-control"]
        )
        parsed = FormalMethodCatalogResponse.model_validate(catalog.json())
        assert len(parsed.items) == 1 and parsed.items[0].available
        assert "expected-never-sent" not in catalog.text
        assert (
            await http.post(path, json=body.model_dump(mode="json"))
        ).status_code == 405
        assert (await http.get(path + "/" + str(body.request_id))).status_code == 404
        page = await http.get(path)
        [prior] = FormalMethodInvocations.model_validate(page.json()).calls
        assert (
            prior.status == "awaiting_approval"
            and prior.reference == frozen.reference
            and not remote.calls
        )
        call = page.json()["calls"][0]["call"]
        assert not {"frozen", "formal_method", "authorization"} & call["detail"].keys()
        assert "expected-never-sent" not in page.text
        url = f"/api/workbench/capability-calls/{call['id']}/decision"
        answer = approval(call).model_dump()
        decision = await http.post(url, json=answer)
        assert decision.status_code == 200 and decision.json()["status"] == "succeeded"
        history = await http.get(path)
        [typed] = FormalMethodInvocations.model_validate(history.json()).calls
        assert typed.outputs == {"receipt": "expected-never-sent"}
        assert typed.status == "succeeded" and len(remote.calls) == 1
        assert "no-store" in history.headers["cache-control"]
        app.dependency_overrides[auth.get_web_current_user] = lambda: principal(OTHER)
        for suffix in ("/formal-methods", "/formal-method-calls"):
            assert (await http.get(base + suffix)).status_code == 404
        assert (await http.post(url, json=answer)).status_code == 404
        assert len(remote.calls) == 1


async def test_authenticated_browser_can_read_history_but_cannot_create_calls(
    db, monkeypatch
):
    _, _, remote, factory, sid = await admitted(db)
    app = application(db, factory)
    del app.dependency_overrides[auth.get_web_current_user]
    browser = session("web", "profile:read")
    browser = browser.model_copy(update={"principal": principal(OWNER)})
    monkeypatch.setattr(
        auth, "web_auth_service", FakeAuthService({"owner-session": browser})
    )
    path = f"/api/workbench/sessions/{sid}/formal-method-calls"
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:
        assert (await http.get(path)).status_code == 401
        http.cookies.set(auth._web_profile.session_cookie_name, "owner-session")
        assert (await http.get(path)).status_code == 200
        headers = {
            "X-CSRF-Token": browser.csrf_token,
            "Origin": next(iter(auth._web_profile.frontend_origins)),
        }
        assert (await http.post(path, json={}, headers=headers)).status_code == 405
        assert not remote.calls
