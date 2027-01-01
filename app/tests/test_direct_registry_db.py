"""HTTP checks for private program registration at the shared center."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from program_draft_fixture import decision, fields
from sqlalchemy import text
from test_auth_routes_security import FakeAuthService, session
from test_capabilities_db import OTHER, OWNER, service
from test_formal_method_use_routes_db import application
from test_program_entrypoints import FUNCTION, OPTIONS
from test_program_entrypoints import revision as mapped_revision
from test_program_environment_requests_db import draft
from test_resource_specialties_db import (
    BANK,
    FUND,
    LOAN,
    STUDY,
    released,
)
from test_resource_specialties_db import (
    OPTIONS as OPTIONS_PATH,
)
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal

from app.domain.workbench.capabilities import digest
from app.domain.workbench.program_drafts import ProgramFields
from app.infrastructure.external.classification_sync import classification_client
from app.interfaces.http.middleware import auth


@pytest.fixture
async def author(db, monkeypatch):
    app = application(db, service)
    app.dependency_overrides[classification_client] = lambda: SimpleNamespace(
        refresh=AsyncMock(return_value=released())
    )
    del app.dependency_overrides[auth.get_web_current_user]
    browser = session("web", "profile:read").model_copy(
        update={"principal": principal(OWNER)}
    )
    other = browser.model_copy(update={"principal": principal(OTHER)})
    monkeypatch.setattr(
        auth,
        "web_auth_service",
        FakeAuthService({"author": browser, "other": other}),
    )
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as client:
        assert (await client.get(DRAFTS)).status_code == 401
        client.cookies.set(auth._web_profile.session_cookie_name, "author")
        yield (
            client,
            {
                "X-CSRF-Token": browser.csrf_token,
                "Origin": next(iter(auth._web_profile.frontend_origins)),
            },
        )


ROOT = "/api/workbench/method-skill-center"
DRAFTS = ROOT + "/program-drafts"


async def test_author_registers_without_skill_or_incubation(author, db):
    client, headers = author
    path = f"{DRAFTS}/{uuid4()}"
    program = draft("3.13")
    data = dict(revision=0, fields=fields(program), origin=None)
    assert (await client.put(path, json=data)).status_code == 403
    assert (
        await client.put(path, json={**data, "owner_actor_id": OTHER}, headers=headers)
    ).status_code == 422
    assert (await client.get(ROOT + "/sources")).status_code == 404
    assert (await client.get(ROOT)).status_code == 404
    old = fields(program)
    del old["launch"]
    assert (
        await client.put(path, json={**data, "fields": old}, headers=headers)
    ).status_code == 422
    previous_fields = {
        k: v for k, v in fields(program).items() if k not in {"filename", "manual"}
    }
    assert (
        await client.put(
            path, json={**data, "fields": previous_fields}, headers=headers
        )
    ).status_code == 422
    assert (await client.get(path)).status_code == 404
    for kind in ("instruction", "script"):
        assert (
            await client.put(
                f"{ROOT}/sources/{uuid4()}/1",
                json={**program.model_dump(mode="json"), "kind": kind},
                headers=headers,
            )
        ).status_code == 405
        assert (
            await client.put(path, json={**data, "kind": kind}, headers=headers)
        ).status_code == 422
    a, b = await asyncio.gather(
        *(client.put(path, json=data, headers=headers) for _ in range(2))
    )
    assert a.status_code == b.status_code == 200
    assert a.json() == b.json() and a.json()["revision"] == 1
    assert (await client.get(path)).json() == a.json()
    assert "no-store" in a.headers["cache-control"]
    assert "content" not in (await client.get(DRAFTS)).json()["items"][0]
    async with db() as s:
        assert not await s.scalar(
            text("SELECT count(*) FROM workbench_registry_sources")
        )
    cmd = decision(a.json())
    url = path + "/decisions"
    assert (await client.post(url, json=cmd)).status_code == 403
    r1, r2 = await asyncio.gather(
        *(client.post(url, json=cmd, headers=headers) for _ in range(2))
    )
    assert r1.status_code == r2.status_code == 200 and r1.json() == r2.json()
    receipt = r1.json()
    assert receipt["fields"] is None and receipt["operation_id"] == cmd["operation_id"]
    assert (await client.get(path)).json() == receipt
    assert (await client.get(DRAFTS)).json() == {"items": [], "more": False}
    saved = receipt["saved"]
    assert saved == dict(
        source_id=saved["source_id"],
        version=1,
        kind="script",
        name=program.name,
        digest=program.content_digest(),
        program_contract=program.program_contract.model_dump(mode="json"),
    )
    versions = ROOT + "/sources/" + saved["source_id"]
    # The first listing has no prior controls or recommendation decisions.
    basis = digest([str(OWNER), saved["source_id"], 1, saved["digest"], 1, 0, 0])
    catalog = await client.post(
        ROOT + "/resources/search",
        json={"kind": "program", "view": "units", "asset_id": saved["source_id"]},
        headers=headers,
    )
    [listed] = catalog.json()["items"]
    unit = listed["unit"]
    assert unit["entry"] in program.program_contract.entries()
    assert unit["revision"] == 1 and unit["classification"] is None
    assert (await client.get(versions + "?revision=1")).json() == [
        {
            **saved,
            "units": {unit["entry"]: unit},
            "state": "active",
            "unread": False,
            "access": "owner",
            "recommended": False,
            "recommendation_basis": basis,
        }
    ]
    revision = versions + "/1?digest=" + saved["digest"]
    got = await client.get(revision)
    assert (
        got.json()["content"] == program.content
        and "no-store" in got.headers["cache-control"]
    )
    assert (
        await client.get(versions + "/1?digest=sha256:" + "0" * 64)
    ).status_code == 404
    assert (await client.delete(revision, headers=headers)).status_code == 405
    assert (await client.put(path, json=data, headers=headers)).status_code == 409
    for change in (
        {"action": "discard"},
        {"stamp": "f" * 64},
        {"operation_id": str(uuid4())},
    ):
        assert (
            await client.post(url, json={**cmd, **change}, headers=headers)
        ).status_code == 409
    edit = {**data, "origin": {k: saved[k] for k in ("source_id", "version", "digest")}}
    second = f"{DRAFTS}/{uuid4()}"
    made = (await client.put(second, json=edit, headers=headers)).json()
    again = {**decision(made), "operation_id": cmd["operation_id"]}
    assert (
        await client.post(second + "/decisions", json=again, headers=headers)
    ).status_code == 409
    assert (
        await client.post(second + "/decisions", json=decision(made), headers=headers)
    ).json()["saved"]["version"] == 2
    assert (await client.post(url, json=cmd, headers=headers)).json() == receipt
    assert (await client.get(versions + "?revision=1")).status_code == 409
    rows = (await client.get(versions + "?revision=2")).json()
    assert [r["version"] for r in rows] == [2, 1]
    for row in rows:
        assert "content" not in row and row["access"] == "owner"
        assert row["recommended"] is False
        assert row["recommendation_basis"] == digest(
            [str(OWNER), saved["source_id"], row["version"], row["digest"], 2, 0, 0]
        )
    assert rows[1]["recommendation_basis"] != basis
    client.cookies.set(auth._web_profile.session_cookie_name, "other")
    for location in (path, second, revision, versions + "?revision=2"):
        assert (await client.get(location)).status_code == 404
    assert (await client.post(url, json=cmd, headers=headers)).status_code == 404
    assert (
        await client.put(f"{DRAFTS}/{uuid4()}", json=edit, headers=headers)
    ).status_code == 409
    async with db() as s:
        assert (
            await s.scalar(text("SELECT count(*) FROM workbench_registry_sources")) == 2
        )
        assert not await s.scalar(
            text(
                "SELECT count(*) FROM workbench_program_drafts WHERE fields IS NOT NULL"
            )
        )
        assert not await s.scalar(text("SELECT count(*) FROM workbench_calls"))


async def test_autosaves_can_be_partial_but_only_valid_content_is_registered(author):
    client, headers = author
    path = f"{DRAFTS}/{uuid4()}"
    original = fields(draft())
    for revision, fault in enumerate(
        (
            dict(content=""),
            dict(content="if ("),
            dict(filename="wrong.sh"),
            dict(purpose=""),
            dict(entrypoint_path="../outside.py"),
            dict(
                input_schema='{"type":"number","type":"object","additionalProperties":false}'
            ),
            dict(dependencies="unversioned"),
        )
    ):
        current = dict(revision=revision, origin=None, fields={**original, **fault})
        a = await client.put(path, json=current, headers=headers)
        assert a.status_code == 200
        assert (
            await client.post(
                path + "/decisions", json=decision(a.json()), headers=headers
            )
        ).status_code == 422
        assert (await client.get(path)).json()["fields"] == current["fields"]
    assert (
        await client.put(path, json={**current, "fields": original}, headers=headers)
    ).status_code == 409
    assert (await client.get(DRAFTS + "?after=" + str(uuid4()))).status_code == 422
    for _ in range(10):
        await client.put(
            f"{DRAFTS}/{uuid4()}",
            json=dict(revision=0, origin=None, fields=original),
            headers=headers,
        )
    page = (await client.get(DRAFTS)).json()
    assert len(page["items"]) == 10 and page["more"]
    last = page["items"][-1]
    more = (
        await client.get(
            DRAFTS, params={"after": last["draft_id"], "before": last["updated_at"]}
        )
    ).json()
    assert [r["draft_id"] for r in more["items"]] == [path.split("/")[-1]] and not more[
        "more"
    ]


async def test_inspection_only_reads_supplied_candidate(author, db):
    from test_program_contracts import DATE_DIFFERENCE_PROGRAM

    client, headers = author
    url = ROOT + "/program-inspections"
    data = dict(
        filename="dates.py",
        candidate_id=str(uuid4()),
        revision=3,
        content=DATE_DIFFERENCE_PROGRAM,
    )
    assert (await client.post(url, json=data)).status_code == 403
    assert (
        await client.post(url, json={**data, "owner": OTHER}, headers=headers)
    ).status_code == 422
    reply = await client.post(url, json=data, headers=headers)
    assert reply.status_code == 200 and "no-store" in reply.headers["cache-control"]
    row = reply.json()
    assert row["candidate_id"] == data["candidate_id"] and row["revision"] == 3
    assert row["outputs"][0]["name"] == "days"
    assert "content" not in row
    async with db() as s:
        for table in (
            "workbench_program_drafts",
            "workbench_registry_sources",
            "workbench_calls",
        ):
            assert not await s.scalar(text(f"SELECT count(*) FROM {table}"))


async def test_registration_keeps_each_program_entry_private_and_separate(author, db):
    client, headers = author
    path = f"{DRAFTS}/{uuid4()}"
    first = ProgramFields.model_validate(
        fields(mapped_revision(OPTIONS, "print(1)"))
    ).model_dump(mode="json")
    other = ProgramFields.model_validate(
        fields(mapped_revision(FUNCTION, "print(1)"))
    ).launch.model_dump(mode="json")
    first["launch"]["classification"] = dict(
        classification_revision=3, service_industries=[BANK], specialties=[LOAN]
    )
    other["classification"] = dict(
        classification_revision=3, service_industries=[FUND], specialties=[STUDY]
    )
    data = dict(revision=0, origin=None, fields={**first, "alternatives": [other]})
    bogus = {**data, "fields": {**first, "classification": other["classification"]}}
    assert (await client.put(path, json=bogus, headers=headers)).status_code == 422
    response = await client.put(path, json=data, headers=headers)
    assert response.status_code == 200, response.text
    original = response.json()
    assert (await client.get(path)).json()["fields"] == original["fields"]
    for patch, status in [
        (dict(classification_revision=2), 409),
        (dict(specialties=[LOAN]), 400),
    ]:
        bad_path = f"{DRAFTS}/{uuid4()}"
        invalid = {**other, "classification": {**other["classification"], **patch}}
        changed = dict(data, fields={**first, "alternatives": [invalid]})
        pending = (await client.put(bad_path, json=changed, headers=headers)).json()
        assert (
            await client.post(
                bad_path + "/decisions", json=decision(pending), headers=headers
            )
        ).status_code == status
        assert (await client.get(bad_path)).json() == pending
    async with db() as s:
        assert not await s.scalar(
            text("SELECT count(*) FROM workbench_resource_specialties")
        )
    cmd = decision(original)
    url = path + "/decisions"
    a, b = await asyncio.gather(
        *(client.post(url, json=cmd, headers=headers) for _ in range(2))
    )
    assert a.status_code == b.status_code == 200, a.text
    assert a.json() == b.json() == (await client.get(path)).json()
    saved = a.json()["saved"]
    assert "classification" not in str(saved)
    unchanged = f"{DRAFTS}/{uuid4()}"
    same = dict(data, origin={k: saved[k] for k in ("source_id", "version", "digest")})
    reviewed = (await client.put(unchanged, json=same, headers=headers)).json()
    assert (
        await client.post(
            unchanged + "/decisions", json=decision(reviewed), headers=headers
        )
    ).status_code == 409
    assert (
        await client.post(
            unchanged + "/decisions",
            json=decision(reviewed, "discard"),
            headers=headers,
        )
    ).status_code == 200
    tags = a.json()["classifications"]
    assert tags["cli"]["affiliations"] == {BANK: [LOAN]}
    assert tags["function:elapsed"]["affiliations"] == {FUND: [STUDY]}
    assert tags["cli"]["operation"] != tags["function:elapsed"]["operation"]
    for entry, tag in tags.items():
        result = (await client.get(OPTIONS_PATH + "/" + tag["operation"])).json()
        assert result["classification"] == tag
        assert result["target"]["asset_id"] == saved["source_id"]
        assert result["target"]["entry"] == entry
    async with db() as s:
        assert (
            await s.scalar(text("SELECT count(*) FROM workbench_registry_sources")) == 1
        )
        assert (
            await s.scalar(text("SELECT count(*) FROM workbench_resource_specialties"))
            == 2
        )
        assert not await s.scalar(text("SELECT count(*) FROM workbench_calls"))
