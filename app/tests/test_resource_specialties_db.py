"""Real directory and approvals. Searching never invokes or enrolls an operation."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from skill_import_fixture import Example, install_example
from sqlalchemy import text
from test_capabilities_db import (
    OPERATION,
    OTHER,
    OWNER,
    TOOLS,
    URL,
    Remote,
    body,
    service,
)
from test_capability_routes_db import application
from test_multiple_program_entries import multi
from test_program_contracts import program_contract
from test_resource_catalog_db import ROOT
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal

from app.application.classification_replica import INDUSTRY, Replica
from app.application.workbench.formal_methods import FormalMethods
from app.domain.classification import Catalog, Definition, Filter, Industry, Specialty
from app.domain.workbench.registry_sources import SourceDraft
from app.domain.workbench.skill_installation import WrittenInput
from app.domain.workbench.tool_registry import ToolRegistration
from app.infrastructure.external.classification_sync import classification_client
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints import capability_routes as routes
from app.interfaces.http.middleware.auth import get_web_current_user


async def test_find_one_approved_operation_in_my_connection(db):
    remote = Remote()
    async with db() as session:
        svc = service(WorkbenchRepository(session), remote)
        connection = await svc.library.create_connection(OWNER, body("unit-browse"))
    async with AsyncClient(
        transport=ASGITransport(application(db, remote)), base_url="http://testserver"
    ) as http:
        result = await http.post(
            ROOT + "/resources/search",
            json={"view": "units", "kind": "mcp", "term": "send"},
        )
        assert result.status_code == 200, result.text
        data = result.json()
        assert data["source_count"] == data["unit_count"] == data["total"] == 1
        [row] = data["items"]
        assert row["id"] == connection["id"]
        assert row["unit"]["entry"] == "send"
        assert row["unit"]["classification"] is None
        assert (
            "inputSchema" not in result.text and "only-server-knows" not in result.text
        )
        assert not remote.calls


OPTIONS = ROOT + "/resources/specialties"
SEARCH = ROOT + "/resources/search"
BANK, FUND = "ind_bank", "ind_fund"
LOAN, STUDY = "spc_loan", "spc_study"


def released(
    revision: int = 3, *, industry_name: str = "Bank", topic_name: str = "Loans"
) -> Catalog:
    return Catalog(
        revision,
        Definition(
            program=1,
            term=INDUSTRY,
            industries=(
                Industry(
                    code=BANK, label=industry_name, meaning="Business", boundary="Test"
                ),
                Industry(code=FUND, label="Fund", meaning="Business", boundary="Test"),
            ),
            specialties=(
                Specialty(
                    code=LOAN,
                    label=topic_name,
                    industry=BANK,
                    meaning="Business",
                    boundary="Test",
                ),
                Specialty(
                    code=STUDY,
                    label="Research",
                    industry=FUND,
                    meaning="Business",
                    boundary="Test",
                ),
            ),
        ),
    )


def correction(item, services, topics, revision=0):
    target = {key: item["unit"][key] for key in ("revision", "definition", "entry")}
    return dict(
        operation=str(uuid4()),
        target=dict(**target, kind=item["kind"], asset_id=item["id"]),
        expected_revision=revision,
        classification_revision=3,
        service_industries=services,
        specialties=topics,
    )


def filters(**choice):
    return dict(classification=dict(revision=3, choices=[choice]))


async def workshop(db, operations=()):
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await session.execute(
                text("""INSERT INTO auth_user(id,issuer,subject,roles,scopes)
                 VALUES (:owner,'test','draft-author','[]','[]')"""),
                {"owner": OWNER},
            )
        svc = FormalMethods(repo, operations=operations)
        replica = create_autospec(Replica, instance=True, spec_set=True)
        replica.refresh.return_value = released()
        query = Filter.model_validate(filters(specialties=[LOAN])["classification"])
        page = await svc.sources("draft-author", query, replica)
        assert "Secret details" not in str(page) and "print(1)" not in str(page)
        matches = page["specialty_matches"]
        return [
            (item, matches[str(i)])
            for i, item in enumerate(page["items"])
            if str(i) in matches
        ]


async def test_only_one_operation_supplies_the_service_and_topic(db):
    remote = Remote()
    tool = dict(TOOLS[0], name="fetch", description="Get a record")
    remote.tools.append(tool)
    second = OPERATION.model_copy(
        update=dict(
            tool_name="fetch",
            descriptor_digest=ToolRegistration.discover(
                "mcp", URL, tool
            ).descriptor_digest,
        )
    )
    operations = (OPERATION, second)

    async def connected():
        async with db() as session:
            yield service(WorkbenchRepository(session), remote, operations=operations)

    async for svc in connected():
        account = await svc.library.create_connection(OWNER, body("classified-pair"))
    app = application(db, remote)
    app.dependency_overrides[routes.service] = connected
    client = SimpleNamespace(
        refresh=AsyncMock(return_value=released()), current=released()
    )
    app.dependency_overrides[classification_client] = lambda: client
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:
        vocab = await http.get(OPTIONS)
        assert vocab.json()["classification_revision"] == 3
        assert "boundary" not in vocab.text and "meaning" not in vocab.text
        rows = (await http.post(SEARCH, json={"view": "units"})).json()
        assert (rows["source_count"], rows["unit_count"], rows["skill_count"]) == (
            1,
            2,
            0,
        )
        fetch, send = rows["items"]
        a = correction(fetch, [BANK], [LOAN])
        b = correction(send, [FUND], [STUDY])
        assert (
            await http.post(OPTIONS, json={**a, "specialties": [STUDY]})
        ).status_code == 400
        assert (
            await http.post(OPTIONS, json={**a, "classification_revision": 2})
        ).status_code == 409
        original = await http.post(OPTIONS, json=a)
        assert original.status_code == 200, original.text
        assert original.json()["classification"]["paths"] == ["Bank / Loans"]
        assert (await http.post(OPTIONS, json=b)).status_code == 200
        [(op, paths)] = await workshop(db, operations)
        assert op["entry"] == fetch["unit"]["entry"] and paths == {
            "paths": ["Bank / Loans"],
            "suggestions": [],
        }
        # Conversation filters narrow visible references before counting, without selecting.
        scoped = dict(view="units", **filters(specialties=[LOAN, STUDY]))
        ref = dict(
            kind="mcp",
            asset_id=fetch["id"],
            revision=fetch["unit"]["revision"],
            entry=fetch["unit"]["entry"],
        )
        inside = await http.post(SEARCH, json={**scoped, "within": [ref, ref]})
        assert inside.status_code == 200, inside.text
        [one] = inside.json()["items"]
        assert one["unit"]["entry"] == ref["entry"] and inside.json()["unit_count"] == 1
        for patch in [
            dict(revision=fetch["unit"]["revision"] + 1),
            dict(asset_id=str(uuid4())),
            dict(entry="absent"),
            dict(kind="program"),
        ]:
            hidden = await http.post(
                SEARCH, json={**scoped, "within": [{**ref, **patch}]}
            )
            assert hidden.json()["total"] == 0 and not hidden.json()["source_count"]
        assert (
            await http.post(SEARCH, json={**scoped, "within": []})
        ).status_code == 422
        detail = f"{ROOT}/installations/connection"
        pin = dict(asset_id=account["id"], revision=account["revision"])
        opened = await http.get(detail, params=pin)
        assert opened.status_code == 200, opened.text
        refreshed = (await http.post(SEARCH, json={"view": "units"})).json()["items"]
        assert opened.json()["units"] == {
            r["unit"]["entry"]: r["unit"] for r in refreshed
        }
        assert (await http.get(detail)).json()["units"] == {}
        lookup = f"{OPTIONS}/{a['operation']}"
        assert (await http.get(lookup)).json() == original.json()
        assert (await http.post(OPTIONS, json=a)).json() == original.json()
        assert (
            await http.post(OPTIONS, json={**b, "operation": a["operation"]})
        ).status_code == 409
        assert (
            await http.post(SEARCH, json=filters(services=[BANK], specialties=[STUDY]))
        ).json()["total"] == 0
        assert (await http.post(SEARCH, json=filters(unclassified=True))).json()[
            "total"
        ] == 0
        assert (
            await http.post(SEARCH, json=filters(specialties=["spc_none"]))
        ).status_code == 400
        assert (await http.post(SEARCH, json=filters(industry=BANK))).status_code == 422
        query = filters(specialties=[LOAN])
        source = (await http.post(SEARCH, json=query)).json()
        assert (
            source["total"] == source["unit_count"] == 1
            and "unit" not in source["items"][0]
        )
        units = {"view": "units", "asset_id": account["id"], **query}
        [hit] = (await http.post(SEARCH, json=units)).json()["items"]
        assert hit["unit"]["entry"] == "fetch"
        choices = [
            correction(hit, [BANK, FUND], [LOAN, STUDY], 1),
            correction(hit, [], [], 1),
        ]
        responses = await asyncio.gather(*(http.post(OPTIONS, json=x) for x in choices))
        assert sorted(r.status_code for r in responses) == [200, 409]
        assert (await http.get(lookup)).json() == original.json()
        assert (
            await http.post(SEARCH, json={**units, "revision": source["revision"]})
        ).status_code == 409
        client.refresh.return_value = released(4)
        assert (await http.post(SEARCH, json=query)).status_code == 409
        client.refresh.side_effect = OSError()
        assert (await http.post(SEARCH, json=query)).status_code == 503
        assert (await http.get(lookup)).status_code == 200
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await http.get(lookup)).status_code == 404
        assert (await http.get(detail, params=pin)).status_code == 404
        assert (await http.post(OPTIONS, json=a)).status_code == 404
        assert (await http.post(SEARCH, json={"view": "units"})).json()["total"] == 0
        app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
        async with db.begin() as session:
            await session.execute(
                text(
                    "UPDATE workbench_capability_assets SET status='disabled' WHERE id=:id"
                ),
                {"id": account["id"]},
            )
        assert (await http.get(lookup)).status_code == 404
        disabled = await http.get(detail, params=pin)
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["units"] == {}
        assert (await http.post(OPTIONS, json=a)).status_code == 404
        assert (await http.post(SEARCH, json={"view": "units"})).json()["total"] == 0
        assert not remote.calls
        async with db() as session:
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM workbench_resource_specialties")
                )
                == 3
            )


async def test_program_entry_and_whole_skill_share_one_filter_without_changing_versions(
    db,
):
    sid = uuid4()
    async with db() as session:
        svc = service(WorkbenchRepository(session))
        await install_example(
            svc,
            OWNER,
            Example(
                source=WrittenInput(kind="written", content="Secret details"),
                name="Guide",
                description="Guidance",
                version="1",
            ),
        )
        async with svc.repo.transaction():
            for n, contract in enumerate(
                (
                    multi(),
                    program_contract(entry="general.py").model_copy(
                        update={"purpose": "Extract tables"}
                    ),
                ),
                1,
            ):
                await svc.repo.register_direct_revision(
                    OWNER,
                    sid,
                    n,
                    SourceDraft(
                        kind="script",
                        name="Reader",
                        content="print(1)",
                        program_contract=contract,
                    ),
                )
    app = application(db, None)
    app.dependency_overrides[classification_client] = lambda: SimpleNamespace(
        refresh=AsyncMock(return_value=released()), current=released()
    )
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:

        async def page(**args):
            result = await http.post(SEARCH, json={"view": "units", **args})
            assert result.status_code == 200, result.text
            assert "Secret details" not in result.text and "print(1)" not in result.text
            return result.json()

        rows = await page()
        assert (rows["source_count"], rows["unit_count"], rows["skill_count"]) == (
            2,
            4,
            1,
        )
        skill = next(r for r in rows["items"] if r["kind"] == "skill")
        programs = [r for r in rows["items"] if r["kind"] == "program"]
        assert {
            r["unit"]["entry"] for r in programs if r["unit"]["revision"] == 1
        } == set(multi().entries())
        first = next(r for r in programs if r["unit"]["revision"] == 1)
        for r in (skill, first):
            command = correction(r, [BANK, FUND], [LOAN, STUDY])
            saved = await http.post(OPTIONS, json=command)
            assert saved.status_code == 200, saved.text
            assert (
                await http.get(f"{OPTIONS}/{command['operation']}")
            ).json() == saved.json()
        assert (await page(**filters(services=[BANK], specialties=[STUDY])))[
            "total"
        ] == 0
        current = (await page())["items"]
        installed = await http.get(
            f"{ROOT}/installations/skill",
            params=dict(asset_id=skill["id"], revision=skill["revision"]),
        )
        assert installed.status_code == 200, installed.text
        assert installed.json()["units"] == {
            "skill": next(r["unit"] for r in current if r["kind"] == "skill")
        }
        versions = await http.get(f"{ROOT}/sources/{sid}", params=dict(revision=2))
        assert versions.status_code == 200, versions.text
        assert [v["version"] for v in versions.json()] == [2, 1]
        for v in versions.json():
            assert v["units"] == {
                r["unit"]["entry"]: r["unit"]
                for r in current
                if r["kind"] == "program" and r["unit"]["revision"] == v["version"]
            }
        rows_by_topic = await workshop(db)
        assert len(rows_by_topic) == 2
        assert {row["kind"] for row, _ in rows_by_topic} == {
            "skill_instruction",
            "registered_script",
        }
        [exact] = [
            row for row, _ in rows_by_topic if row["kind"] == "registered_script"
        ]
        assert exact["version"] == "1" and exact["entry"] == first["unit"]["entry"]
        choices = f"{ROOT}/program-choices"
        assert (await http.get(choices)).status_code == 405
        legacy = await http.post(
            choices, params={"term": "Reader", "page": "2"}, json={}
        )
        assert legacy.status_code == 422
        query = await http.post(
            choices, json={"term": "Reader", **filters(specialties=[LOAN, STUDY])}
        )
        assert query.status_code == 200, query.text
        [hit] = query.json()["items"]
        assert hit["pin"]["version"] == 1
        assert hit["entries"] == [first["unit"]["entry"]]
        assert "print(1)" not in query.text
        none = await http.post(
            choices, json=filters(services=[BANK], specialties=[STUDY])
        )
        assert none.json() == {"items": [], "more": False}
        technical_program = await http.post(
            choices, json={"term": "extract tables", **filters(unclassified=True)}
        )
        [technical_hit] = technical_program.json()["items"]
        assert technical_hit["pin"]["version"] == 2
        assert "entries" not in technical_hit
        stale = await http.post(
            choices,
            json={
                "classification": dict(revision=2, choices=[dict(specialties=[LOAN])])
            },
        )
        assert stale.status_code == 409
        matching = await page(**filters(specialties=[LOAN, STUDY]))
        assert (matching["total"], matching["skill_count"]) == (2, 1)
        # The current program's purpose must not bring in a different entry from v1.
        technical = await page(term="extract tables", **filters(unclassified=True))
        assert [r["unit"]["entry"] for r in technical["items"]] == ["general.py"]
        assert not (await page(term="extract tables", **filters(specialties=[LOAN])))[
            "total"
        ]
        rest = await page(term="general.py", **filters(unclassified=True))
        assert rest["total"] == 1 and rest["items"][0]["unit"]["revision"] == 2
        assert (await page(**filters(unclassified=True)))["total"] == 2
        async with db() as session:
            assert (
                await session.scalar(
                    text(
                        "SELECT count(*) FROM workbench_registry_sources WHERE source_id=:id"
                    ),
                    dict(id=sid),
                )
                == 2
            )
