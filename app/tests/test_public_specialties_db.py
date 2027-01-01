"""Only the corresponding maintainer can change a verified public edition."""

import asyncio
from unittest.mock import AsyncMock, create_autospec
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_capabilities_db import Remote
from test_capability_routes_db import application
from test_mcp_intake_db import role
from test_platform_programs_db import world
from test_resource_specialties_db import (
    BANK,
    FUND,
    LOAN,
    STUDY,
    correction,
    filters,
    released,
)
from test_workbench_ledger_db import OTHER, OWNER
from test_workbench_ledger_db import db as db

from app.application.classification_replica import Replica
from app.application.workbench.resource_catalog import classify, search
from app.domain.workbench.resource_catalog import ResourceEdit, ResourceSearch
from app.infrastructure.external.classification_sync import classification_client
from app.infrastructure.storage.postgres import get_db_session
from app.infrastructure.workbench.mcp_intake import MANAGER, OPS, REVIEW
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.admin import review_sessions
from app.interfaces.http.middleware.auth import (
    get_admin_browser_session,
    require_knowbench_admin,
)
from core.config import get_settings

BASE = "/api/admin/v1/resource-specialties"


def admin(db, monkeypatch, job, staff=None):
    app = application(db, Remote())
    operator = staff or role(job)
    client = create_autospec(Replica, instance=True)
    client.refresh.return_value = released()
    client.current = released()
    live = AsyncMock(return_value=operator)
    monkeypatch.setattr(review_sessions, "check_current", live)

    async def session():
        async with db() as s:
            yield s

    app.dependency_overrides[get_db_session] = session
    app.dependency_overrides[require_knowbench_admin] = lambda: operator
    app.dependency_overrides[get_admin_browser_session] = lambda: object()
    app.dependency_overrides[classification_client] = lambda: client
    return (
        AsyncClient(
            transport=ASGITransport(app),
            base_url="http://testserver",
            cookies={
                get_settings().browser_profile("admin").session_cookie_name: str(
                    uuid4()
                )
            },
        ),
        live,
        client,
    )


async def test_only_business_manager_can_organize_platform_programs_and_skills(
    db, monkeypatch
):
    _, _, sample, _, _ = await world(db, multi=True)
    http, _, _ = admin(db, monkeypatch, MANAGER)
    async with http:
        page = await http.get(BASE, params={"kind": "program"})
        assert page.status_code == 200, page.text
        assert "no-store" in page.headers["cache-control"]
        rows = page.json()["items"]
        assert rows and all(
            r["target"]["source"] == str(sample.source_id) for r in rows
        )
        assert "content" not in page.text and "account" not in page.text
        assert (await http.get(BASE, params={"kind": "skill"})).json()["items"]
        assert (await http.get(BASE, params={"kind": "mcp"})).status_code == 403
    for job in (REVIEW, OPS, "knowbench.environment"):
        http, _, _ = admin(db, monkeypatch, job)
        async with http:
            for kind in ("program", "skill"):
                assert (await http.get(BASE, params={"kind": kind})).status_code == 403


def adjustment(target, *, prior=0, bank=True):
    return dict(
        target=target,
        operation=str(uuid4()),
        expected_revision=prior,
        classification_revision=3,
        service_industries=[BANK if bank else FUND],
        specialties=[LOAN if bank else STUDY],
    )


async def test_concurrent_edits_lookup_and_revoked_assignment(db, monkeypatch):
    http, live, client = admin(db, monkeypatch, MANAGER)
    async with http:
        page = (await http.get(BASE, params={"kind": "skill"})).json()
        row = page["items"][0]
        body = adjustment(row["target"])
        link = f"{BASE}/receipts/{body['operation']}"
        denied = role(MANAGER)
        operator = live.return_value
        for change, status in [
            (dict(classification_revision=2), 409),
            (dict(specialties=[STUDY]), 400),
            (dict(target=dict(row["target"], definition="f" * 64)), 404),
            (dict(target=dict(row["target"], revision=999)), 404),
            (dict(target=dict(row["target"], kind="mcp")), 403),
            (dict(target=dict(row["target"], asset_id=str(uuid4()))), 422),
        ]:
            assert (
                await http.post(BASE, json={**body, **change})
            ).status_code == status
        live.return_value = denied
        assert (await http.post(BASE, json=body)).status_code == 403
        assert (await http.get(link)).status_code == 404
        live.return_value = operator
        a, b = await asyncio.gather(*(http.post(BASE, json=body) for _ in range(2)))
        assert a.status_code == b.status_code == 200
        assert a.json() == b.json() == (await http.get(link)).json()
        assert a.json()["change"]["revision"] == 1
        assert (
            await http.post(BASE, json=dict(body, specialties=[]))
        ).status_code == 409
        assert (
            await http.get(BASE, params={"kind": "skill", "revision": page["revision"]})
        ).status_code == 409
        commands = [adjustment(row["target"], prior=1, bank=False) for _ in range(2)]
        pair = await asyncio.gather(*(http.post(BASE, json=c) for c in commands))
        assert sorted(r.status_code for r in pair) == [200, 409]
        assert (await http.get(link)).json() == a.json()
        after = (await http.get(BASE, params={"kind": "skill"})).json()["items"][0]
        assert [r["revision"] for r in after["history"]] == [2, 1]
        assert (
            await http.get(BASE, params={"kind": "skill", "unclassified": "true"})
        ).json()["total"] == page["total"] - 1
    other, _, _ = admin(db, monkeypatch, MANAGER)
    async with other:
        assert (await other.get(link)).status_code == 404
        peer_page = await other.get(BASE, params={"kind": "skill"})
        assert all(
            r["operation"] is None for r in peer_page.json()["items"][0]["history"]
        )

    async with db() as s:
        for table, expected in [
            ("workbench_public_specialties", 2),
            ("workbench_resource_specialties", 0),
            ("workbench_tasks", 0),
            ("workbench_calls", 0),
            ("workbench_budget_ledger", 0),
            ("workbench_usage_outbox", 0),
            ("workbench_skill_installations", 0),
        ]:
            assert await s.scalar(text(f"SELECT count(*) FROM {table}")) == expected


async def test_only_one_licensed_entry_matches_and_personal_empty_stays_empty(
    db, monkeypatch
):
    factory, _, sample, _, _ = await world(db, multi=True)
    http, _, client = admin(db, monkeypatch, MANAGER)
    async with http:
        page = (await http.get(BASE, params={"kind": "program"})).json()
        target = next(
            r["target"]
            for r in page["items"]
            if r["target"]["entry"] == "cli" and r["target"]["revision"] == 2
        )
        body = adjustment(target)
        saved = await http.post(BASE, json=body)
        assert saved.status_code == 200, saved.text
        public = saved.json()
        query = ResourceSearch.model_validate(
            dict(
                view="units",
                asset_id=sample.source_id,
                kind="program",
                **filters(specialties=[LOAN]),
            )
        )
        async with db() as s:
            svc = factory(WorkbenchRepository(s))
            result = await search(svc, OWNER, query, client)
            [match] = result.items
            assert (
                match.unit
                and match.unit.entry == "cli"
                and match.unit.classification is None
            )
            assert (
                match.unit.public_classification
                and match.unit.public_classification.paths == ("Bank / Loans",)
            )
            assert public["change"]["operation"] not in result.model_dump_json()
            assert not (await search(svc, OTHER, query, client)).items
            private = ResourceEdit.model_validate(
                correction(match.model_dump(mode="json"), [], [])
            )
            await classify(svc, OWNER, private, client)
        assert (
            await http.post(BASE, json=adjustment(target, prior=1, bank=False))
        ).status_code == 200
        async with db() as s:
            svc = factory(WorkbenchRepository(s))
            assert not (await search(svc, OWNER, query, client)).items
            query = ResourceSearch.model_validate(
                dict(
                    view="units",
                    kind="program",
                    asset_id=sample.source_id,
                    **filters(unclassified=True),
                )
            )
            [cleared] = (await search(svc, OWNER, query, client)).items
            assert (
                cleared.unit
                and cleared.unit.classification
                and not cleared.unit.classification.paths
            )
        async with db.begin() as s:
            await s.execute(
                text(
                    "UPDATE workbench_registry_sources SET withdrawn_at=now() WHERE source_id=:id AND version=2"
                ),
                dict(id=sample.source_id),
            )
        assert (
            await http.get(f"{BASE}/receipts/{body['operation']}")
        ).status_code == 404
        assert (await http.post(BASE, json=body)).status_code == 404


async def test_public_mcp_never_counts_a_private_variant_or_authorizes_a_call(
    db, monkeypatch
):
    from test_capabilities_db import TOOLS, body, service
    from test_mcp_reviews_db import setup

    settings, staff, _, _, conflict = await setup(db, monkeypatch)
    monkeypatch.setattr(
        "app.infrastructure.workbench.public_specialties.get_settings", lambda: settings
    )
    monkeypatch.setattr(
        "app.infrastructure.workbench.public_directory.get_settings", lambda: settings
    )
    http, live, client = admin(db, monkeypatch, REVIEW, staff)
    remote = Remote()
    async with db() as s:
        await service(WorkbenchRepository(s), remote).library.create_connection(
            OWNER, body("for-public")
        )
    async with http:
        params = {"kind": "mcp"}
        response = await http.get(BASE, params=params)
        assert "office@example.test" not in response.text
        items = response.json()["items"]
        target = next(
            row["target"] for row in items if row["target"]["entry"] == TOOLS[0]["name"]
        )
        change = adjustment(target)
        conflict.return_value.result = "same"
        assert (await http.post(BASE, json=change)).status_code == 403
        conflict.return_value.result = "different"
        forged = dict(change, target=dict(target, definition="a" * 64))
        assert (await http.post(BASE, json=forged)).status_code == 404
        result = await http.post(BASE, json=change)
        assert result.status_code == 200, result.text
        after = (
            await http.get(BASE, params={**params, "term": target["entry"]})
        ).json()["items"]
        assert [(row["target"], row["history"]) for row in after if row["history"]] == [
            (target, [result.json()["change"]])
        ]
        calls = conflict.await_count
        assert (
            await http.get(f"{BASE}/receipts/{change['operation']}")
        ).json() == result.json()
        assert conflict.await_count == calls
    query = ResourceSearch.model_validate(
        dict(view="units", kind="mcp", **filters(specialties=[LOAN]))
    )
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote)
        [entry] = (await search(svc, OWNER, query, client)).items
        assert (
            entry.unit
            and entry.unit.public_classification
            and entry.unit.entry == target["entry"]
        )
        assert not (await search(svc, OTHER, query, client)).items
        assert not remote.calls
        assert not await s.scalar(
            text("SELECT count(*) FROM workbench_mcp_operation_decisions")
        )
        assert not await s.scalar(text("SELECT count(*) FROM workbench_calls"))


async def test_shared_skill_is_matched_only_after_installation(db, monkeypatch):
    from test_capabilities_db import service
    from test_platform_skills_db import confirm

    from app.infrastructure.workbench.platform_skills import platform_catalog

    http, _, client = admin(db, monkeypatch, MANAGER)
    async with http:
        target = (await http.get(BASE, params={"kind": "skill"})).json()["items"][0][
            "target"
        ]
        result = await http.post(BASE, json=adjustment(target))
        assert result.status_code == 200
    query = ResourceSearch.model_validate(
        dict(view="units", kind="skill", **filters(specialties=[LOAN]))
    )
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        svc.platform_skills = platform_catalog()
        assert not (await search(svc, OWNER, query, client)).items
        asset = await confirm(svc, svc.platform_skills[target["source"]].offer)
        [match] = (await search(svc, OWNER, query, client)).items
        assert (
            str(match.id) == asset["id"]
            and match.unit
            and match.unit.public_classification
        )
        assert match.unit.entry == "skill" and not match.unit.classification
        assert not (await search(svc, OTHER, query, client)).items
