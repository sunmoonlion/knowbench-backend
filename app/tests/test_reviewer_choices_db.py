"""A reusable preference has no authority to dispatch or disclose a credential."""

from uuid import uuid4

import httpx
from model_connection_fixture import disable_model, preference_request, register_model
from pricing_fixture import SAMPLE_RATE
from test_formal_method_use_routes_db import application
from test_workbench_ledger_db import OTHER, OWNER
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal

from app.bootstrap.workbench import reviewer_choices
from app.domain.workbench.pricing import PriceList
from app.domain.workbench.review_routes import ReviewGrant
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints import workbench_routes as routes
from app.interfaces.http.middleware.auth import get_web_current_user
from core.config import Settings


async def configured(db, patch):
    import app.bootstrap.workbench as bootstrap

    url = "https://models.example.test/v1"
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            row = await register_model(
                repo,
                owner_actor_id=OWNER,
                sandbox_id=None,
                provider="one",
                model_names=["kimi-k3", "second"],
                base_url=url,
            )
    credential = str(row["id"])
    base = {"provider": "one", "model": "kimi-k3", "family": "first"}
    alternate = {**base, "model": "second", "family": "second"}
    tariff = {
        "provider": "one",
        "base_url": url,
        "context_tokens": 1000,
        "output_tokens": 100,
    }
    settings = Settings(
        WORKBENCH_SANDBOX_MODEL_PROVIDER="one",
        WORKBENCH_SANDBOX_MODEL="kimi-k3",
        WORKBENCH_SANDBOX_PROVIDER_BASE_URL=url,
        WORKBENCH_REVIEW_ROUTES=[base, alternate],
        workbench_instruction_routes=[
            {**tariff, "model": r["model"]} for r in (base, alternate)
        ],
    )
    patch.setattr(bootstrap, "get_settings", lambda: settings)
    patch.setattr(
        bootstrap,
        "model_prices",
        PriceList(
            "test", "CNY", {("one", v): SAMPLE_RATE for v in ("kimi-k3", "second")}
        ),
    )
    return reviewer_choices(), credential, url


async def test_reviewer_settings_are_owner_scoped_and_recheck_each_connection(
    db, monkeypatch
):
    policy, credential, url = await configured(db, monkeypatch)
    monkeypatch.setattr(routes, "reviewer_choices", lambda: policy)
    app = application(db, lambda repo: None)
    app.dependency_overrides[routes.require_workbench_enabled] = lambda: None

    async def request_session():
        async with db() as s:
            yield s

    app.dependency_overrides[routes.get_db_session] = request_session
    path = "/api/workbench/prefs"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://testserver"
    ) as client:
        read = await client.get(path)
        assert read.status_code == 200 and "no-store" in read.headers["cache-control"]
        assert "never-read-secret" not in read.text
        (first,) = read.json()["model_options"]
        assert first["review"] and "destination" not in first
        async with db() as session:
            review = await policy.choices(WorkbenchRepository(session), OWNER)
            (option,) = review["options"]
            assert (
                option["destination"] == url + "/responses"
                and option["quote"]["maximum"]
            )
        second = {**option["pin"], "model": "second"}

        async def choose(view, pin):
            return await client.put(
                path, json=preference_request(view, role_bindings={"reviewer": pin})
            )

        for invalid in (second, {**option["pin"], "credential_id": str(uuid4())}):
            assert (await choose(read.json(), invalid)).status_code == 409
        policy.grants = (ReviewGrant(**second, base_url=url),)
        fresh = (await client.get(path)).json()
        assert (await choose(read.json(), second)).status_code == 409
        tariffs = policy.tariffs
        policy.tariffs = ()
        unpriced = (await client.get(path)).json()
        assert unpriced["model_options"] == []
        assert (await choose(unpriced, second)).status_code == 409
        policy.tariffs = tariffs
        saved = await choose(fresh, second)
        assert (
            saved.status_code == 200 and saved.json()["receipt"]["reviewer"] == second
        )
        op = saved.json()["receipt"]["operation"]
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        other = (await client.get(path)).json()
        assert (
            other["model_options"] == []
            and (await choose(other, second)).status_code == 409
        )
        assert (await client.get(path + "/receipts/" + op)).status_code == 404
        app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
        async with db() as session:
            repo = WorkbenchRepository(session)
            async with repo.transaction():
                await disable_model(repo, OWNER, credential)
        stale = (await client.get(path)).json()
        assert stale["model_options"] == []
        reviewer = next(r for r in stale["role_models"] if r["ai_role"] == "reviewer")
        assert reviewer["credential_id"] == credential and reviewer["model"] == "second"
        assert (await choose(stale, None)).json()["receipt"]["reviewer"] is None
