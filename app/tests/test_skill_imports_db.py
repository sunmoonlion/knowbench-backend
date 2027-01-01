import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from skill_import_fixture import BASE, decide_example
from sqlalchemy import text
from test_capabilities_db import OTHER, OWNER, service
from test_capability_routes_db import application
from test_resource_specialties_db import (
    BANK,
    FUND,
    LOAN,
    OPTIONS,
    SEARCH,
    STUDY,
    correction,
    released,
)
from test_skill_installation import COMMIT, CONTENT, archive
from test_skill_package import archive as zip_package
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed

from app.application.workbench import skill_imports
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.skill_installation import SkillConfirmation, SkillPreview
from app.infrastructure.external.classification_sync import classification_client
from app.infrastructure.workbench.repository import WorkbenchRepository


def request(kind="written", **fields):
    return SkillPreview.model_validate(
        dict(preview_id=uuid4(), source=dict(kind=kind, **fields))
    )


def decision(item, kind="repository", **fields):
    return SkillConfirmation.model_validate(
        dict(
            operation_id=uuid4(),
            kind=kind,
            path=item["path"],
            digest=item["digest"],
            **fields,
        )
    )


async def test_local_import_fill_only_missing_fields_and_query_without_reinstalling(db):
    await seed(db)
    async with AsyncClient(
        transport=ASGITransport(application(db, None)), base_url="http://testserver"
    ) as client:
        for path in (
            "skills",
            "skill-packages",
            "skill-sources/preview",
            "skill-sources/install",
        ):
            assert (
                await client.post("/api/workbench/capabilities/" + path, json={})
            ).status_code == 404
        source = request(
            "markdown",
            content="---\nname: 回执整理\nversion: 3\ntool_requirements:\n  - url: https://mail.example.test/mcp\n    name: query\n---\n仅处理获准的回执。",
        )
        result = await client.post(BASE, json=source.model_dump(mode="json"))
        assert result.status_code == 200, result.text
        [item] = result.json()["candidates"]
        assert (
            item["name"] == "回执整理"
            and item["version"] == "3"
            and item["description"] is None
        )
        endpoint = f"{BASE}/{source.preview_id}/confirm"
        body = decision(
            item, "markdown", description="整理", tool_requirements=item["requirements"]
        ).model_dump(mode="json")
        for patch in (
            dict(name="override"),
            dict(version="new"),
            dict(tool_requirements=[]),
            dict(kind="written"),
        ):
            assert (
                await client.post(endpoint, json={**body, **patch})
            ).status_code == 409
        assert (
            await client.post(endpoint, json={**body, "dependencies": ["private"]})
        ).status_code == 422
        saved = await client.post(endpoint, json=body)
        assert saved.status_code == 201, saved.text
        asset = saved.json()
        assert asset["detail"]["display_name"] == "回执整理" and asset[
            "name"
        ].startswith("skill-")
        assert (
            "dependencies" not in asset["detail"] and "content" not in asset["detail"]
        )
        assert (await client.post(endpoint, json=body)).json() == asset
        conflict = await client.post(endpoint, json={**body, "description": "other"})
        assert conflict.status_code == 409
        receipt = await client.get(BASE + "/results/" + body["operation_id"])
        assert (
            receipt.json() == asset and "no-store" in receipt.headers["cache-control"]
        )
        assert (await client.get(f"{BASE}/{source.preview_id}")).status_code == 409
        assert (
            await client.get(
                "/api/workbench/capabilities/skills/" + asset["id"] + "/instructions"
            )
        ).status_code == 404
        async with db() as session:
            svc = service(WorkbenchRepository(session))
            with pytest.raises(NotFound):
                await skill_imports.receipt(svc, OTHER, body["operation_id"])
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM workbench_capability_assets")
                )
                == 1
            )
            assert (
                await session.scalar(
                    text(
                        "SELECT count(*) FROM workbench_skill_imports WHERE preview IS NOT NULL"
                    )
                )
                == 0
            )
            assert (
                await session.scalar(text("SELECT count(*) FROM workbench_calls")) == 0
            )


async def test_cancellation_expiry_stale_preview_and_wrong_owner(db):
    await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        source = request(content="Instructions")
        page = await skill_imports.preview(svc, OWNER, source)
        confirm = decision(
            page["candidates"][0],
            "written",
            name="测试",
            version="2",
            description="用于测试",
        )
        with pytest.raises(NotFound):
            await skill_imports.install(svc, OTHER, source.preview_id, confirm)
        changed = request(content="changed").model_copy(
            update={"preview_id": source.preview_id}
        )
        with pytest.raises(IdempotencyConflict):
            await skill_imports.preview(svc, OWNER, changed)
        async with repo.transaction():
            await repo.stage_skill_import(OWNER, source.preview_id, None, None)
        with pytest.raises(StaleStateVersion):
            await skill_imports.install(svc, OWNER, source.preview_id, confirm)
        with pytest.raises(IdempotencyConflict):
            await skill_imports.preview(svc, OWNER, source)
        other = request(content="Instructions")
        await skill_imports.preview(svc, OWNER, other)
        async with repo.transaction():
            await s.execute(
                text(
                    "UPDATE workbench_skill_imports SET expires_at=now() - interval '1 minute'"
                )
            )
        with pytest.raises(StaleStateVersion):
            await skill_imports.install(svc, OWNER, other.preview_id, confirm)
        async with repo.transaction():
            assert await repo.cleanup_skill_imports() == 2
        assert not await repo.capability_assets(OWNER)


async def test_ambiguous_zip_exposes_manifest_but_cannot_install(db):
    await seed(db)
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        source = request(
            "zip",
            archive_base64=zip_package(
                {"SKILL.md": CONTENT, "a/SKILL.md": CONTENT, "a/run.py": "NEVER_RUN"}
            ),
        )
        page = await skill_imports.preview(svc, OWNER, source)
        [item] = page["candidates"]
        assert item["nested"] == ["a/SKILL.md"] and item["scripts"] == ["a/run.py"]
        with pytest.raises(CapabilityError, match="nested"):
            await skill_imports.install(
                svc, OWNER, source.preview_id, decision(item, "zip", version="1")
            )
        assert not await svc.repo.capability_assets(OWNER)


async def test_repository_scope_search_change_and_disabled_reimport(db):
    await seed(db)

    class Remote:
        commit = COMMIT
        marker: str | None = None
        calls = 0

        async def fetch(self, url):
            self.calls += 1
            files = {f"repo/{i}/SKILL.md": CONTENT for i in range(6)}
            files["repo/SKILL.md"] = CONTENT
            return dict(
                repository=url,
                prefix="",
                archive=archive(files, commit=self.marker or self.commit),
                commit=self.commit,
            )

    async with db() as s:
        svc = service(WorkbenchRepository(s))
        remote = Remote()
        svc.skill_source = remote
        source = request("repository", url="https://github.com/test/fixtures")
        remote.marker = "f" * 40
        with pytest.raises(CapabilityError, match="requested commit"):
            await skill_imports.preview(svc, OWNER, source)
        assert await svc.repo.skill_import(OWNER, source.preview_id) is None
        await s.rollback()
        remote.marker = None
        page = await skill_imports.preview(svc, OWNER, source)
        assert (
            page["total"] == 7
            and len(page["candidates"]) == 5
            and len(page["candidates"][0]["nested"]) == 6
        )
        row = await svc.repo.skill_import(OWNER, source.preview_id)
        assert len(skill_imports.page(row, offset=5)["candidates"]) == 2
        [item] = skill_imports.page(row, search="5")["candidates"]
        body = decision(item)
        remote.commit = "d" * 40
        with pytest.raises(StaleStateVersion):
            await skill_imports.install(svc, OWNER, source.preview_id, body)
        remote.commit = COMMIT
        remote.marker = "e" * 40
        with pytest.raises(CapabilityError, match="requested commit"):
            await skill_imports.install(svc, OWNER, source.preview_id, body)
        assert not await svc.repo.capability_assets(OWNER)
        assert await svc.repo.skill_import_receipt(OWNER, body.operation_id) is None
        await s.rollback()
        remote.marker = None
        asset = await skill_imports.install(svc, OWNER, source.preview_id, body)
        assert len(asset["detail"]["files"]) == 1
        assert await skill_imports.install(svc, OWNER, source.preview_id, body) == asset
        assert remote.calls == 5
        await decide_example(svc, OWNER, asset["id"], "disable")
        again = source.model_copy(update={"preview_id": uuid4()})
        await skill_imports.preview(svc, OWNER, again)
        same = await skill_imports.install(svc, OWNER, again.preview_id, decision(item))
        assert same["id"] == asset["id"] and same["status"] == "disabled"
        denied = source.model_copy(update={"preview_id": uuid4()})
        await skill_imports.preview(svc, OWNER, denied)
        with pytest.raises(StaleStateVersion):
            await skill_imports.install(
                svc,
                OWNER,
                denied.preview_id,
                decision(
                    item,
                    classification=dict(
                        classification_revision=3,
                        service_industries=[BANK],
                        specialties=[LOAN],
                    ),
                ),
            )
        assert not await s.scalar(
            text("SELECT count(*) FROM workbench_resource_specialties")
        )
        assert len(await svc.repo.capability_assets(OWNER)) == 1


async def test_skill_purpose_and_contract_are_versioned_without_trusting_origin(db):
    import runpy
    from pathlib import Path

    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from pydantic import ValidationError
    from sqlalchemy.exc import DBAPIError

    _, _, sid = await seed(db)
    source = request(
        "markdown",
        content="""---
name: order-audit
description: Check delivery receipts
version: "3"
tool_requirements:
  - url: https://orders.example.test/mcp
    name: lookup_receipt
    purpose: Only to verify a missing confirmation
    descriptor_digest: "{}"
---
Compare orders and receipts.""".format("a" * 64),
    )
    extra = dict(url="https://calendar.example.test/mcp", name="cutoff")
    async with db() as session:
        svc = service(WorkbenchRepository(session))
        page = await skill_imports.preview(svc, OWNER, source)
        [item] = page["candidates"]
        [declared] = item["requirements"]
        assert declared["purpose"] == "Only to verify a missing confirmation"
        assert "origin" not in declared
        for change in (
            dict(origin="declared"),
            dict(connection_id=str(uuid4())),
            dict(purpose=" "),
            dict(descriptor_digest="invalid"),
        ):
            with pytest.raises(ValidationError):
                decision(
                    item, "markdown", tool_requirements=[declared, {**extra, **change}]
                )
        for change in (dict(purpose="Every order"), dict(descriptor_digest="b" * 64)):
            with pytest.raises(StaleStateVersion):
                await skill_imports.install(
                    svc,
                    OWNER,
                    source.preview_id,
                    decision(
                        item, "markdown", tool_requirements=[{**declared, **change}]
                    ),
                )
        with pytest.raises(CapabilityError, match="Describe when"):
            await skill_imports.install(
                svc,
                OWNER,
                source.preview_id,
                decision(item, "markdown", tool_requirements=[declared, extra]),
            )
        assert not await svc.repo.capability_assets(OWNER)
        confirmed = {**extra, "purpose": "When the cutoff falls on a public holiday"}
        body = decision(item, "markdown", tool_requirements=[declared, confirmed])
        asset = await skill_imports.install(svc, OWNER, source.preview_id, body)
        assert await skill_imports.install(svc, OWNER, source.preview_id, body) == asset
        assert asset["detail"]["tool_requirements"] == [
            {**declared, "origin": "declared"},
            {**confirmed, "origin": "confirmed"},
        ]
        selection = await svc.choices.selection(OWNER, sid)
        assert not selection["tools"] and not selection["skills"]
        assert not await svc.actions.calls(OWNER, sid)
        detail = await svc.library.installation(
            OWNER, "skill", asset["id"], asset["revision"]
        )
        deps = detail["asset"]["detail"]["dependency_status"]
        assert [d["origin"] for d in deps] == ["declared", "confirmed"]
        assert all(not d["candidates"] for d in deps)
        assert deps[0]["descriptor_digest"] == "a" * 64

    def downgrade(session):
        migration = runpy.run_path(
            str(
                Path(__file__).parents[1]
                / "alembic/versions/20261221_0153_skill_dependency_origin.py"
            )
        )
        with Operations.context(MigrationContext.configure(session.connection())):
            migration["downgrade"]()

    async with db() as session:
        with pytest.raises(DBAPIError, match="Keep the Skill dependency evidence"):
            await session.run_sync(downgrade)
        await session.rollback()
        assert (
            await WorkbenchRepository(session).capability_asset(OWNER, asset["id"])
        )["detail"]["tool_requirements"] == asset["detail"]["tool_requirements"]


@pytest.mark.parametrize("committed", [True, False])
async def test_migration_keeps_original_account_scope_and_fails_closed_on_missing_origin(
    db, committed
):
    import json
    import runpy
    from pathlib import Path

    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy.exc import DBAPIError
    from test_capabilities_db import OPERATION, TOOLS, URL

    from app.domain.workbench.capabilities import tool_key
    from app.domain.workbench.skill_dependencies import SkillOperations
    from app.domain.workbench.tool_operations import OperationCatalog

    migration = runpy.run_path(
        str(
            Path(__file__).parents[1]
            / "alembic/versions/20261218_0128_skill_imports.py"
        )
    )

    origins = runpy.run_path(
        str(
            Path(__file__).parents[1]
            / "alembic/versions/20261221_0153_skill_dependency_origin.py"
        )
    )

    def run(session, action):
        conn = session.connection()
        with Operations.context(MigrationContext.configure(conn)):
            if action == "downgrade":
                origins[action]()
                migration[action]()
            else:
                migration[action]()
                origins[action]()

    first, second, skill = map(str, (uuid4(), uuid4(), uuid4()))
    async with db() as session:
        await session.run_sync(run, "downgrade")
        url = URL

        async def add(identity, kind, detail):
            await session.execute(
                text("""INSERT INTO workbench_capability_assets
            (id, owner_actor_id,kind,name,detail,status,request_id,request_digest)
            VALUES (:id,:owner,:kind,'test',cast(:detail as jsonb),'active',:key,'test')"""),
                dict(
                    id=identity,
                    owner=OWNER,
                    kind=kind,
                    detail=json.dumps(detail),
                    key=identity,
                ),
            )

        original = [tool_key(first, "send")]
        await add(skill, "skill", dict(dependencies=original))
        link = dict(url=url, tools=TOOLS, account_label="test")
        await add(second, "connection", link)
        await session.commit()
        with pytest.raises(DBAPIError, match="unresolved private Skill"):
            await session.run_sync(run, "upgrade")
        await session.rollback()
        await add(first, "connection", link)
        if committed:
            await session.commit()
        await session.run_sync(run, "upgrade")
        await session.commit()

        async def read():
            return await session.scalar(
                text("SELECT detail FROM workbench_capability_assets WHERE id=:id"),
                dict(id=skill),
            )

        detail = await read()
        assert detail == {
            "tool_requirements": [
                dict(connection_id=first, url=url, name="send", origin="unverified")
            ]
        }
        options = [
            dict(kind="connection", id=k, name=k, detail=link, status="active")
            for k in (first, second)
        ]
        [need] = SkillOperations(OperationCatalog((OPERATION,)), options).dependencies(
            dict(detail=detail), [tool_key(second, "send")]
        )
        assert need["status"] == "selection_required" and need["origin"] == "unverified"
        assert [c["connection_id"] for c in need["candidates"]] == [first]
        await session.run_sync(run, "downgrade")
        assert (await read())["dependencies"] == original


async def test_skill_preview_classifies_only_on_install_and_keeps_the_original_receipt(
    db,
):
    await seed(db)
    app = application(db, None)
    replica = SimpleNamespace(
        refresh=AsyncMock(return_value=released()), current=released()
    )
    app.dependency_overrides[classification_client] = lambda: replica
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:
        source = request("written", content="分类核对，核对许可范围内的申请。")
        preview = await http.post(BASE, json=source.model_dump(mode="json"))
        [item] = preview.json()["candidates"]
        endpoint = f"{BASE}/{source.preview_id}/confirm"
        body = decision(
            item, "written", name="分类核对", description="核对申请", version="1"
        ).model_dump(mode="json")
        choice = dict(
            classification_revision=3, service_industries=[BANK], specialties=[LOAN]
        )
        order = dict(body, classification=choice)
        for patch, status in (
            (dict(classification_revision=2), 409),
            (dict(specialties=[STUDY]), 400),
            (dict(entry="program"), 422),
            (dict(industry=BANK), 422),
            (dict(service_industries=[], specialties=[]), 409),
        ):
            invalid = dict(order, classification={**choice, **patch})
            assert (await http.post(endpoint, json=invalid)).status_code == status
        async with db() as s:
            for table in (
                "workbench_capability_assets",
                "workbench_resource_specialties",
                "workbench_calls",
            ):
                assert not await s.scalar(text(f"SELECT count(*) FROM {table}"))
        saved, again = await asyncio.gather(
            http.post(endpoint, json=order), http.post(endpoint, json=order)
        )
        assert saved.status_code == 201, saved.text
        original = saved.json()
        assert original["operation_id"] == body["operation_id"]
        assert "classification" not in original["detail"]
        assigned = original["classification"]
        assert assigned["operation"] == body["operation_id"]
        assert assigned["affiliations"] == {BANK: [LOAN]}
        assert (
            await http.get(BASE + "/results/" + body["operation_id"])
        ).json() == original
        assert again.status_code == 201 and again.json() == original
        [row] = (await http.post(SEARCH, json=dict(view="units", kind="skill"))).json()[
            "items"
        ]
        assert row["unit"]["classification"] == assigned
        later = correction(row, [FUND], [STUDY], revision=1)
        assert (await http.post(OPTIONS, json=later)).status_code == 200
        assert (
            await http.get(BASE + "/results/" + body["operation_id"])
        ).json() == original
        conflict = {**later, "operation": body["operation_id"]}
        assert (await http.post(OPTIONS, json=conflict)).status_code == 409
        assert (await http.post(endpoint, json=order)).json() == original
        assert (await http.post(endpoint, json=body)).status_code == 409
        async with db() as s:
            svc = service(WorkbenchRepository(s))
            with pytest.raises(NotFound):
                await skill_imports.receipt(svc, OTHER, body["operation_id"])
            assert (
                await s.scalar(
                    text("SELECT count(*) FROM workbench_resource_specialties")
                )
                == 2
            )
            assert (
                await s.scalar(text("SELECT count(*) FROM workbench_capability_assets"))
                == 1
            )
            assert not await s.scalar(text("SELECT count(*) FROM workbench_calls"))
