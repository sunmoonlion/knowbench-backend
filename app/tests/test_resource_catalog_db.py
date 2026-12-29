"""Exercise actual owner checks, grouped versions and page boundaries."""

import hashlib
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from instruction_history_fixture import instruction_row
from sqlalchemy import text
from test_capabilities_db import OTHER, OWNER, body, service
from test_capability_routes_db import application
from test_program_contracts import program_contract
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal

from app.domain.workbench.registry_sources import SourceDraft
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware.auth import get_web_current_user

ROOT = "/api/workbench/method-skill-center"


async def test_resource_paging_rechecks_owner_filter_and_visibility(db):
    first, second, legacy = uuid4(), uuid4(), uuid4()
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            old = await instruction_row(
                repo, OWNER, legacy, 1, "Secret", "Old instructions"
            )
            for owner, sid, version, name in (
                (OWNER, first, 1, "Private older name"),
                (OWNER, first, 2, "Office"),
                (OWNER, second, 1, "Office Archive"),
                (OTHER, first, 1, "Other user"),
            ):
                await repo.register_direct_revision(
                    owner,
                    sid,
                    version,
                    SourceDraft(
                        kind="script",
                        name=name,
                        content="private",
                        program_contract=program_contract(entry="office.py"),
                    ),
                )
    app = application(db, None)
    url = ROOT + "/resources/search"
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:

        async def search(**params):
            return await http.post(
                url,
                json={
                    "kind": "program",
                    "limit": 1,
                    "term": " ＯＦＦＩＣＥ ",
                    **params,
                },
            )

        result = await search()
        data = result.json()
        assert data["total"] == 2
        assert (
            data["items"][0]["id"] == str(first) and data["items"][0]["revision"] == 2
        )
        assert (
            "Secret" not in result.text
            and "private" not in result.text
            and "digest" not in result.text
        )
        assert (await search(term="Private")).json()["total"] == 0
        assert (await search(asset_id=str(second))).json()["total"] == 1
        assert (await search(owner=OTHER)).status_code == 422
        assert (await search(page=2)).status_code == 422
        next_page = {"page": 2, "revision": data["revision"]}
        assert (await search(**next_page, term="")).status_code == 409
        assert (await search(**next_page, limit=2)).status_code == 409
        assert (await search(**next_page, attention=True)).status_code == 409
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await search(**next_page)).status_code == 409
        assert (await search(term="")).json()["total"] == 1
        app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
        assert (
            await http.post(ROOT + "/grants/search", json={"asset_id": str(legacy)})
        ).json()["matched"] == 0
        [history] = (
            await http.post(
                ROOT + "/grants/search",
                json={"asset_id": str(legacy), "view": "inactive"},
            )
        ).json()["items"]
        assert history["paths"][0]["state"] == "unavailable"
        old_path = f"{ROOT}/sources/{legacy}/1?digest={old['digest']}"
        assert (await http.get(old_path)).status_code == 404
        assert (await http.delete(old_path)).status_code in (404, 405)
        async with db() as s:
            async with s.begin():
                await s.execute(
                    text(
                        "UPDATE workbench_registry_sources SET name='changed' WHERE kind='instruction' OR (source_id=:sid AND version=1)"
                    ),
                    {"sid": first},
                )
        assert (await search(**next_page)).json()["items"][0]["id"] == str(second)
        versions = (await http.get(f"{ROOT}/sources/{second}?revision=1")).json()
        assert (
            await http.delete(
                f"{ROOT}/sources/{second}/1?digest={versions[0]['digest']}"
            )
        ).status_code == 405
        assert (await search(**next_page)).status_code == 200
        target = f"{ROOT}/sources/{second}/1"
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from app.domain.workbench.formal_method_admission_generated import (
            ProgramDraftInventory,
        )
        from app.interfaces.endpoints.program_reference_routes import author_drafts

        lookup = AsyncMock(return_value=None)
        app.dependency_overrides[author_drafts] = lambda: SimpleNamespace(
            inventory=lookup
        )
        offline = (
            await http.get(
                target + "/control", params={"digest": versions[0]["digest"]}
            )
        ).json()
        assert offline["impact"]["uses"]["workshop"] is None
        assert "withdraw" in offline["allowed"] and "delete" not in offline["allowed"]
        lookup.return_value = ProgramDraftInventory(total=16, fingerprint="f" * 64)
        review = (
            await http.get(
                target + "/control", params={"digest": versions[0]["digest"]}
            )
        ).json()
        assert review["state"] == "active"
        assert review["impact"]["uses"]["workshop"] == 16
        assert "workshop" in review["deletion_blocks"]
        command = dict(
            operation_id=str(uuid4()),
            source_id=str(second),
            version=1,
            digest=versions[0]["digest"],
            revision=review["revision"],
            action="withdraw",
            impact_digest=review["impact_digest"],
        )
        lookup.return_value = ProgramDraftInventory(total=16, fingerprint="c" * 64)
        stale = await http.post(ROOT + "/program-controls", json=command)
        assert stale.status_code == 409
        receipt_url = ROOT + "/program-controls/" + str(command["operation_id"])
        assert (await http.get(receipt_url)).status_code == 404
        fresh = (
            await http.get(
                target + "/control", params={"digest": versions[0]["digest"]}
            )
        ).json()
        assert fresh["impact"] == review["impact"]
        assert fresh["impact_digest"] != review["impact_digest"]
        command["impact_digest"] = fresh["impact_digest"]
        command["operation_id"] = str(uuid4())
        decision = await http.post(ROOT + "/program-controls", json=command)
        assert decision.status_code == 200, decision.text
        assert decision.json()["state"] == "withdrawn"
        assert decision.json()["impact"] == review["impact"]
        lookup.return_value = ProgramDraftInventory(total=0, fingerprint="d" * 64)
        current = (
            await http.get(
                target + "/control", params={"digest": versions[0]["digest"]}
            )
        ).json()
        assert current["latest"] == decision.json()
        assert current["impact"]["uses"]["registration"] == "withdrawn"
        assert current["impact"]["uses"]["workshop"] == 0
        lookup.side_effect = AssertionError(
            "idempotent lookup must not depend on workshop"
        )
        assert (
            await http.post(ROOT + "/program-controls", json=command)
        ).json() == decision.json()
        receipt_url = ROOT + "/program-controls/" + str(command["operation_id"])
        assert (await http.get(receipt_url)).json() == decision.json()
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await http.get(receipt_url)).status_code == 404
        app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
        assert (await search(**next_page)).status_code == 409
        assert (await search()).json()["total"] == 2
        [closed] = (await search(asset_id=str(second))).json()["items"]
        assert closed["status"] == "withdrawn" and closed["attention"]
        async with db() as s:
            assert (
                await s.execute(
                    text(
                        "SELECT withdrawn_at IS NULL FROM workbench_registry_sources WHERE source_id=:id"
                    ),
                    {"id": legacy},
                )
            ).scalar_one()


async def test_personal_accounts_and_repair_filter(db):
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        a = await svc.library.create_connection(OWNER, body("first-owner"))
        b = await svc.library.create_connection(
            OWNER, body("second-owner").model_copy(update={"account_label": "Archive"})
        )
        async with svc.repo.transaction():
            item = await svc.repo.capability_asset(OWNER, a["id"])
            a = await svc.repo.capability_update(
                OWNER,
                a["id"],
                a["revision"],
                status="reauth_required",
                detail=item["detail"],
            )
            assert a["credential_ref"] is None
            assert not await s.scalar(
                text(
                    "SELECT count(*) FROM workbench_mcp_credentials WHERE connection_id=:id"
                ),
                dict(id=a["id"]),
            )
    app = application(db, None)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:
        r = await http.post(ROOT + "/resources/search", json={"kind": "mcp"})
        rows = r.json()["items"]
        assert len(rows) == 4 and rows[0]["id"] == a["id"]
        for q, pin in [({"attention": True}, a), ({"term": "archive"}, b)]:
            data = (await http.post(ROOT + "/resources/search", json=q)).json()
            assert data["total"] == 1 and data["items"][0]["id"] == pin["id"]
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (
            await http.get(
                ROOT + "/installations/connection",
                params={"asset_id": a["id"], "revision": a["revision"]},
            )
        ).status_code == 404


def rebuild(sync):
    import runpy
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = runpy.run_path(
        str(
            Path(__file__).resolve().parents[1]
            / "alembic/versions/20261230_0171_resource_search.py"
        )
    )
    with Operations.context(MigrationContext.configure(sync.connection())):
        migration["downgrade"]()
        migration["upgrade"]()


async def test_uncontracted_program_remains_visible_for_reauthoring_but_not_use(db):
    source_id = uuid4()
    digest = "sha256:" + hashlib.sha256(b"print(1)").hexdigest()
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await session.execute(
                text("""
                    INSERT INTO workbench_registry_sources
                        (owner_actor_id,source_id,version,kind,name,content,digest)
                    VALUES (:owner,:source,1,'script','legacy.py','print(1)',:digest)
                """),
                {"owner": OWNER, "source": source_id, "digest": digest},
            )
            await session.run_sync(rebuild)
        from app.application.workbench.resource_catalog import search
        from app.domain.workbench.resource_catalog import ResourceSearch

        page = await search(
            service(repo), OWNER, ResourceSearch.model_validate({"kind": "program"})
        )
        [item] = [row for row in page.items if row.id == source_id]
        assert item.status == "missing_contract" and item.attention
        assert item.purpose == ""
        assert not await repo.direct_registrations(OWNER)
        [revision] = await repo.program_versions(OWNER, source_id, 1)
        assert revision["program_contract"] is None
        from app.domain.workbench.program_execution import program_input
        from app.domain.workbench.registry_sources import SourceRevision

        source = SourceRevision.from_row(
            await repo.direct_revision(OWNER, source_id, 1, digest)
        )
        import pytest

        with pytest.raises(ValueError, match="contract is unavailable"):
            program_input(source, {})


async def test_authorized_summary_survives_index_rebuild_and_loses_revoked_dependency(
    db,
):
    import pytest
    from skill_import_fixture import Example, install_example
    from test_capabilities_db import URL

    from app.application.workbench.resource_catalog import search
    from app.domain.workbench.errors import StaleStateVersion
    from app.domain.workbench.resource_catalog import ResourceSearch
    from app.domain.workbench.skill_installation import WrittenInput

    async with db() as session:
        svc = service(WorkbenchRepository(session))
        account = await svc.library.create_connection(OWNER, body("summary-rebuild"))
        await install_example(
            svc,
            OWNER,
            Example(
                source=WrittenInput(kind="written", content="NEVER_LOAD_GUIDE"),
                name="portable",
                description="Straße",
                version="1",
                tool_requirements=[dict(url=URL, name="send", purpose="Send")],
            ),
        )
        async with svc.repo.transaction():
            await svc.repo.register_direct_revision(
                OWNER,
                uuid4(),
                1,
                SourceDraft(
                    kind="script",
                    name="STRASSE",
                    content="NEVER_LOAD_PROGRAM",
                    program_contract=program_contract(),
                ),
            )
        query = ResourceSearch(term="ＳＴＲＡＳＳＥ", limit=1)
        first = await search(svc, OWNER, query)
        assert first.total == 2 and not first.items[0].attention
        async with svc.repo.transaction():
            await session.run_sync(rebuild)
        after = await search(svc, OWNER, query)
        assert first.revision == after.revision
        continuation = ResourceSearch(
            term=query.term, limit=1, page=2, revision=first.revision
        )
        last = await search(svc, OWNER, continuation)
        assert {last.items[0].kind, first.items[0].kind} == {"skill", "program"}
        assert not last.items[0].attention
        async with svc.repo.transaction():
            [doc] = (
                await session.scalars(
                    text(
                        "SELECT catalog_entry::text FROM workbench_capability_assets WHERE id=:aid"
                    ),
                    dict(aid=account["id"]),
                )
            ).all()
            assert all(
                token not in doc
                for token in (
                    "only-server-knows",
                    "inputSchema",
                    "outputSchema",
                    "NEVER_LOAD",
                )
            )
            await svc.repo.capability_update(
                OWNER,
                account["id"],
                account["revision"],
                status="disabled",
                detail=account["detail"],
            )
        with pytest.raises(StaleStateVersion):
            await search(svc, OWNER, continuation)
        blocked = await search(svc, OWNER, ResourceSearch(kind="skill", attention=True))
        assert blocked.total == 1 and blocked.items[0].status == "missing_dependency"
        assert not (await search(svc, OTHER, ResourceSearch(term=query.term))).total
