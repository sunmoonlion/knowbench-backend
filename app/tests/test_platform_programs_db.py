"""Real catalog, permissions, trial records and method picker with test-only licenses."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from examples.fulfillment.prepare import arguments
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_formal_method_use_routes_db import application
from test_fulfillment_example import multiple_entries
from test_program_contracts import program_contract
from test_registry_source_tasks_db import setup
from test_source_licenses import license_record
from test_workbench_ledger_db import OTHER, OWNER
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal

from app.application.workbench.resource_history import detail
from app.application.workbench.source_tasks import drive_script, preview, submit
from app.domain.workbench.errors import (
    IdempotencyConflict,
    NotFound,
    StaleStateVersion,
    WorkbenchError,
)
from app.domain.workbench.registry_sources import (
    PlatformPublication,
    RegisteredSource,
    SourceDraft,
)
from app.domain.workbench.source_licenses import SourceLicenseCatalog
from app.domain.workbench.source_tasks import TrialApproval
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints.program_reference_routes import author_drafts
from app.interfaces.http.middleware.auth import get_web_current_user

ROOT = "/api/workbench/method-skill-center"
SUBJECT = principal(OWNER).subject


def license_for(source, reference=True, trial=True, entry="run.py", **changes):
    return license_record(
        source=dict(
            kind="registered_script",
            source=str(source.source_id),
            version=str(source.version),
            digest=source.digest,
            entry=entry,
        ),
        subject=SUBJECT,
        rights={"execute": False, "deliver": False},
        program={
            "release": source.release_digest(),
            "view": True,
            "reference": reference,
            "trial": trial,
        },
        **changes,
    )


async def world(db, *, multi=False):
    _, sample, factory, executor = await setup(db, "script")
    pid, private = uuid4(), uuid4()
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await s.execute(
                text(
                    "INSERT INTO auth_user(id,issuer,subject,roles,scopes) VALUES (:a,'test',:user,'[]','[]')"
                ),
                dict(a=OWNER, user=SUBJECT),
            )
            releases = []
            for v in (1, 2, 3):
                draft = (
                    multiple_entries()
                    if multi
                    else SourceDraft(
                        kind="script",
                        name="同名履约",
                        content=f"print('protected edition {v}')",
                        program_contract=program_contract(
                            {"to": {"type": "string"}},
                            {"receipt": {"type": "string"}},
                            entry="run.py",
                        ),
                    )
                )
                publication = PlatformPublication(source_id=pid, version=v, draft=draft)
                stamp = publication.metadata().release_digest()
                with pytest.raises(StaleStateVersion):
                    await repo.register_platform_revision(
                        publication, "sha256:" + "0" * 64
                    )
                row = await repo.register_platform_revision(publication, stamp)
                with pytest.raises(StaleStateVersion):
                    await repo.register_platform_revision(publication, stamp)
                releases.append(RegisteredSource.model_validate(dict(row)))
                await repo.register_direct_revision(OWNER, private, v, draft)
            await repo.register_direct_revision(OTHER, uuid4(), 1, draft)
            with pytest.raises(IdempotencyConflict):
                await repo.register_direct_revision(OWNER, pid, 1, draft)
    target = releases[1]
    licenses = [license_for(target, entry="cli" if multi else "run.py")]

    def build(repo):
        svc = factory(repo)
        svc.formal_sources.operations.script_tariff = svc.operations.script_tariff
        svc.formal_sources.source_licenses = SourceLicenseCatalog(tuple(licenses))
        return svc

    sample = sample.model_copy(
        update=dict(source_id=pid, version=target.version, digest=target.digest)
    )
    return build, executor, sample, licenses, releases


async def test_multi_entry_license_never_exposes_another_launch(db):
    from app.application.workbench.resource_catalog import program_versions, search
    from app.domain.workbench.resource_catalog import ResourceSearch

    factory, executor, sample, _, _ = await world(db, multi=True)
    async with db() as s:
        svc = factory(WorkbenchRepository(s))
        registry = svc.formal_sources.registry
        visible = await program_versions(svc, OWNER, SUBJECT, sample.source_id, 2)
        [listing] = visible
        page = await search(
            svc,
            OWNER,
            ResourceSearch(view="units", asset_id=sample.source_id, kind="program"),
        )
        assert page.source_count == page.unit_count == 1
        assert [
            (row.unit.entry, row.unit.revision) for row in page.items if row.unit
        ] == [("cli", 2)]
        assert listing.access != "owner" and listing.program_contract is not None
        assert list(listing.units) == ["cli"]
        assert listing.access.entry_key == "cli"
        assert listing.program_contract.entrypoint.kind == "cli"
        assert not listing.program_contract.alternatives
        rows = (await svc.formal_sources.sources(SUBJECT))["items"]
        assert [
            item["entry"] for item in rows if item["source"] == str(sample.source_id)
        ] == ["cli"]
        own = [
            item["entry"]
            for item in rows
            if item["source"] != str(sample.source_id) and item["version"] == "2"
        ]
        assert set(own) == {"cli", "function:fulfillment", "script_file"}
        sample = sample.model_copy(update={"arguments": arguments()})
        for entry in ("function:fulfillment", "script_file", "fulfillment.py"):
            with pytest.raises(NotFound):
                await registry.program_interface(
                    SUBJECT, sample.source_id, 2, sample.digest, entry
                )
            with pytest.raises(WorkbenchError):
                await preview(
                    svc, OWNER, sample.model_copy(update={"entry_key": entry})
                )
        approved = await preview(
            svc, OWNER, sample.model_copy(update={"entry_key": "cli"})
        )
        assert approved.entry_key == "cli"
        assert not executor.calls


async def test_authorized_versions_only_and_no_management(db):
    factory, _, sample, records, sources = await world(db)
    target = sources[1]
    pid = str(target.source_id)
    app = application(db, factory)
    workshop = AsyncMock()
    app.dependency_overrides[author_drafts] = lambda: workshop
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as client:

        async def page(**kwargs):
            return await client.post(
                ROOT + "/resources/search",
                json={"kind": "program", "term": "履约", **kwargs},
            )

        rows = (await page()).json()
        assert rows["total"] == 2
        assert {r["origin"]: r["version_count"] for r in rows["items"]} == {
            "平台提供": 1,
            "本人创建": 3,
        }
        item = next(r for r in rows["items"] if r["id"] == pid)
        assert item["revision"] == 2
        cursor = (await page(limit=1)).json()["revision"]
        path = ROOT + "/sources/" + pid
        response = await client.get(path, params=dict(revision=2))
        assert response.status_code == 200, response.text
        [listing] = response.json()
        assert listing["access"]["reference"] and listing["access"]["trial"]
        assert list(listing["units"]) == ["run.py"]
        assert listing["recommendation_basis"] is None
        assert not any(
            x in response.text
            for x in (
                "protected edition",
                "evidence",
                sources[2].digest,
                sources[0].digest,
            )
        )
        for suffix in ("/2", "/2/control"):
            result = await client.get(path + suffix, params=dict(digest=sample.digest))
            assert result.status_code == 404, result.text
        rejected = await client.post(
            ROOT + "/program-controls",
            json=dict(
                source_id=pid,
                version=2,
                digest=sample.digest,
                action="withdraw",
                operation_id=str(uuid4()),
                revision=0,
                impact_digest="a" * 64,
            ),
        )
        assert rejected.status_code == 404, rejected.text
        workshop.inventory.assert_not_awaited()
        grants = await client.post(
            ROOT + "/grants/search", json=dict(basis="platform", asset_id=pid)
        )
        [grant] = grants.json()["items"]
        assert grant["paths"][0]["state"] == "active"
        assert grant["paths"][0]["version"] == "2"
        assert "evidence" not in grants.text
        records[0] = license_for(target, revision=2, trial=False)
        assert (await page(page=2, limit=1, revision=cursor)).status_code == 409
        assert not (await client.get(path, params=dict(revision=2))).json()[0][
            "access"
        ]["trial"]
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await page()).json()["total"] == 1
        assert (await client.get(path, params=dict(revision=2))).status_code == 404
        app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
        records[0] = license_for(target, status="revoked")
        assert (await page()).json()["total"] == 1
        assert (await client.get(path, params=dict(revision=2))).status_code == 404


@pytest.mark.parametrize(
    "case", ["reference", "trial", "withdraw", "changed", "wrong_release", "expired"]
)
async def test_platform_program_actions_are_independent(db, case):
    build, executor, sample, records, releases = await world(db)
    source = releases[1]
    if case == "expired":
        records[0] = license_for(source, expires_at="2021-01-01T00:00:00Z")
    if case == "wrong_release":
        records[0] = license_for(source.model_copy(update={"name": "another"}))
    if case == "reference":
        records[0] = license_for(source, trial=False)
    if case == "trial":
        records[0] = license_for(source, reference=False)
    async with db() as s:
        svc = build(WorkbenchRepository(s))
        registry = svc.formal_sources.registry
        rows = (await svc.formal_sources.sources(SUBJECT))["items"]
        matches = [r for r in rows if r["source"] == str(sample.source_id)]
        if case in ("trial", "expired", "wrong_release"):
            assert not matches
            with pytest.raises(NotFound):
                await registry.program_interface(
                    SUBJECT, sample.source_id, 2, sample.digest, "run.py"
                )
        else:
            [entry] = matches
            assert entry["license_basis"] == records[0].basis
            assert entry["version"] == "2"
            public = await registry.program_interface(
                SUBJECT, sample.source_id, 2, sample.digest, "run.py"
            )
            assert public.program_access is not None
            assert "protected edition" not in public.model_dump_json()
            frozen = registry.direct_source(source, basis=records[0].basis)
            with pytest.raises(NotFound):
                await registry.execution_asset(OWNER, frozen)
        if case in ("reference", "expired", "wrong_release"):
            with pytest.raises(WorkbenchError):
                await preview(svc, OWNER, sample)
            assert not executor.calls
            return
        offer = await preview(svc, OWNER, sample)
        body = TrialApproval(**sample.model_dump(), basis=offer.basis)
        if case == "changed":
            records[0] = license_for(source, revision=2)
            with pytest.raises(WorkbenchError):
                await submit(build(svc.repo), OWNER, body)
            assert not executor.calls
            return
        task = await submit(svc, OWNER, body)
        if case == "withdraw":
            records[0] = license_for(source, status="revoked")
            await drive_script(build(svc.repo), task)
            assert (
                not executor.calls
                and (await svc.repo.get_task(task))["state"] == "REJECTED"
            )
            return
        await drive_script(svc, task)
        await svc.delivery.reconcile_scripts()
        await drive_script(svc, task)
        assert (await svc.repo.get_task(task))["state"] == "SUCCEEDED"
        [cid] = executor.calls
        usage = await detail(svc.repo, OWNER, cid, methods=svc.formal_sources)
        assert usage.authority == "platform" and usage.current == "ended"
        assert usage.asset_id == sample.source_id and usage.version == "2"
        assert "protected edition" not in usage.model_dump_json()
        records.clear()
        expired = await detail(
            svc.repo, OWNER, cid, methods=build(svc.repo).formal_sources
        )
        assert expired.current == "withdrawn" and expired.status == usage.status
        assert await submit(build(svc.repo), OWNER, body) == task
        assert executor.calls == [cid]
