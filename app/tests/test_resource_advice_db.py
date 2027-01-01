"""Only scoped evidence can suggest a published node. A suggestion is never a decision."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from skill_import_fixture import Example, install_example
from sqlalchemy import text
from test_capabilities_db import OWNER, service
from test_capability_routes_db import application
from test_program_contracts import program_contract
from test_resource_specialties_db import (
    BANK,
    LOAN,
    OPTIONS,
    SEARCH,
    correction,
    filters,
    released,
    workshop,
)
from test_workbench_ledger_db import db as db

from app.domain.workbench.registry_sources import SourceDraft
from app.domain.workbench.skill_installation import WrittenInput
from app.infrastructure.external.classification_sync import classification_client
from app.infrastructure.workbench.repository import WorkbenchRepository


async def test_suggestions_are_scoped_by_visible_revision_and_never_replace_a_choice(
    db,
):
    sid = uuid4()
    async with db() as session:
        svc = service(WorkbenchRepository(session))
        await install_example(
            svc,
            OWNER,
            Example(
                WrittenInput(
                    kind="written", content="Never disclose these instructions."
                ),
                "Review",
                "Bank / Loans",
                "1",
            ),
        )
        async with svc.repo.transaction():
            for n, purpose in enumerate(
                ("Bank / Loans", "This does not cover Bank / Loans"), 1
            ):
                await svc.repo.register_direct_revision(
                    OWNER,
                    sid,
                    n,
                    SourceDraft(
                        kind="script",
                        name="Reader",
                        content="print('Bank / Loans')",
                        program_contract=program_contract(entry="read.py").model_copy(
                            update={"purpose": purpose}
                        ),
                    ),
                )
    hits = await workshop(db)
    assert len(hits) == 2
    assert all(hit == {"paths": [], "suggestions": ["Bank / Loans"]} for _, hit in hits)
    app = application(db, None)
    client = SimpleNamespace(
        refresh=AsyncMock(return_value=released()), current=released()
    )
    app.dependency_overrides[classification_client] = lambda: client
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:

        async def units(**condition):
            reply = await http.post(SEARCH, json={"view": "units", **condition})
            assert reply.status_code == 200, reply.text
            assert "Never disclose" not in reply.text and "print(" not in reply.text
            return reply.json()

        loan = filters(services=[BANK], specialties=[LOAN])
        data = await units(**loan)
        assert (data["source_count"], data["unit_count"], data["skill_count"]) == (
            2,
            2,
            1,
        )
        for item in data["items"]:
            u = item["unit"]
            assert u["revision"] == 1 and u["classification"] is None
            assert u["suggestion"]["paths"] == ["Bank / Loans"]
            assert u["suggestion"]["source"] == "purpose"
        async with db() as session:
            assert not await session.scalar(
                text("SELECT count(*) FROM workbench_resource_specialties")
            )
        [other] = (await units(**filters(unclassified=True)))["items"]
        assert other["unit"]["revision"] == 2 and other["unit"]["suggestion"] is None
        skill = next(i for i in data["items"] if i["kind"] == "skill")
        erased = await http.post(OPTIONS, json=correction(skill, [], []))
        assert erased.status_code == 200, erased.text
        [program] = (await units(**loan))["items"]
        assert program["kind"] == "program"
        assert (
            await http.post(OPTIONS, json=correction(program, [BANK], [LOAN]))
        ).status_code == 200
        [manual] = (await units(**loan))["items"]
        assert manual["unit"]["classification"]["revision"] == 1
        assert manual["unit"]["suggestion"] is None
        assert all(i["unit"]["suggestion"] is None for i in (await units())["items"])


@pytest.mark.parametrize("late", [False, True])
async def test_released_default_agent_title_matches_only_the_exact_public_definition(
    db, monkeypatch, late
):
    from unittest.mock import create_autospec

    from cryptography.fernet import Fernet
    from test_capabilities_db import Remote, body
    from test_instruction_runner_db import drive, stack
    from test_resource_specialties_db import FUND, STUDY
    from test_wording_turns_db import prepare

    from app.application.classification_replica import Replica
    from app.application.workbench.resource_catalog import classify, search
    from app.domain.workbench.resource_catalog import ResourceEdit, ResourceSearch

    title = "通信 / 发送通知"
    cipher = Fernet(Fernet.generate_key())
    run = await stack(
        db,
        setup_case=prepare,
        cipher=cipher,
        patch=monkeypatch,
        case="public",
        result={"title": title, "purpose": "发送一条通知", "category": "通信"},
    )
    run.driver.credential_cipher = cipher
    run.units.ready = True
    catalog = released(industry_name="通信", topic_name="发送通知")
    client = create_autospec(Replica, instance=True)
    client.refresh.return_value = catalog
    client.current = catalog
    query = ResourceSearch.model_validate(
        dict(view="units", kind="mcp", **filters(specialties=[LOAN]))
    )
    remote = Remote()
    remote.subject = "public-account"
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote)
        connected = await svc.library.create_connection(OWNER, body("public-advice"))
        first = await search(
            svc, OWNER, ResourceSearch(view="units", kind="mcp"), client
        )
        [source] = first.items
        assert source.unit and source.unit.suggestion is None
    if late:
        async with db() as s:
            svc = service(WorkbenchRepository(s), remote)
            await classify(
                svc,
                OWNER,
                ResourceEdit.model_validate(
                    correction(source.model_dump(mode="json"), [FUND], [STUDY])
                ),
                client,
            )
    await drive(run)
    assert len(run.provider_requests) == 1
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote)
        label = await s.scalar(
            text(
                "select title from workbench_mcp_labels where source='model' and connection_id is null"
            )
        )
        assert label == title
        visible = await search(
            svc, OWNER, ResourceSearch(view="units", kind="mcp"), client
        )
        assert visible.total == 1
        assert str(visible.items[0].id) == connected["id"]
        unit = visible.items[0].unit
        assert unit is not None
        result = await search(svc, OWNER, query, client)
        assert not remote.calls and len(run.provider_requests) == 1
        if late:
            assert unit.classification and unit.classification.affiliations == {
                FUND: (STUDY,)
            }
            assert unit.suggestion is None and result.total == 0
            return
        assert unit.suggestion
        assert result.total == 1
        [row] = result.items
        assert str(row.id) == connected["id"]
        assert (
            row.unit and row.unit.suggestion and row.unit.suggestion.paths == (title,)
        )
        assert row.unit.suggestion.source == "agent_name" and row.suggested
        assert (
            row.unit.public_classification is None and row.unit.classification is None
        )


async def test_ambiguous_and_conflicting_visible_paths_never_select_a_node(db):
    from app.domain.classification import Catalog, Definition

    d = released(topic_name="Risk / Loans").definition
    loan, study = d.specialties
    parent = loan.model_copy(update={"code": "spc_risk", "label": "Risk"})
    child = loan.model_copy(
        update={"code": "spc_child", "parent": parent.code, "label": "Loans"}
    )
    catalog = Catalog(
        3,
        Definition(
            program=d.program,
            term=d.term,
            industries=d.industries,
            specialties=(loan, study, parent, child),
        ),
    )
    async with db() as session:
        svc = service(WorkbenchRepository(session))
        await install_example(
            svc,
            OWNER,
            Example(
                WrittenInput(kind="written", content="Check a sample."),
                "Fund / Research",
                "Bank / Risk / Loans",
                "1",
            ),
        )
    app = application(db, None)
    app.dependency_overrides[classification_client] = lambda: SimpleNamespace(
        current=catalog
    )
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:
        result = await http.post(SEARCH, json={"view": "units"})
        assert result.status_code == 200, result.text
        [skill] = result.json()["items"]
        assert skill["unit"]["suggestion"] is None
