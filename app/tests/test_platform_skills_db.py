"""A public guide supplies instructions, never an account, a tool or a device grant."""

from hashlib import sha256

import pytest
from sqlalchemy import text
from test_capabilities_db import OTHER, OWNER, service
from test_skill_imports_db import decision, request
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed

from app.application.workbench import resource_catalog, skill_imports
from app.application.workbench.resource_catalog import search as search_resources
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.platform_skills import PublishedSkill
from app.domain.workbench.resource_catalog import ResourceSearch
from app.infrastructure.workbench.platform_skills import platform_catalog
from app.infrastructure.workbench.repository import WorkbenchRepository


def source(offer):
    return request(
        "platform", slug=offer.slug, release=offer.release, sha256=offer.sha256
    )


async def confirm(svc, offer):
    req = source(offer)
    [entry] = (await skill_imports.preview(svc, OWNER, req))["candidates"]
    body = decision(
        entry, "platform", switch=(entry.get("comparison") or {}).get("switch")
    )
    return await skill_imports.install(svc, OWNER, req.preview_id, body)


async def test_builtin_guidance_requires_explicit_install_and_grants_no_control(db):
    _, _, prior = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        svc.platform_skills = platform_catalog()
        installed = []
        for release in svc.platform_skills.values():
            offer = release.offer
            old = source(offer)
            candidate = (await skill_imports.preview(svc, OWNER, old))["candidates"][0]
            assert candidate["name"] == offer.name
            assert candidate["instructions"] == release.content
            assert not candidate["scripts"] and not candidate["requirements"]
            with pytest.raises(NotFound):
                await skill_imports.install(
                    svc, OTHER, old.preview_id, decision(candidate, "platform")
                )
            asset = await confirm(svc, offer)
            assert asset["name"] == offer.slug
            assert (
                asset["detail"]["platform"]["sha256"]
                == sha256(release.content.encode()).hexdigest()
            )
            assert (await confirm(svc, offer))["id"] == asset["id"]
            installed.append(asset["id"])
        assert len(installed) == 2
        assert not (await svc.choices.selection(OWNER, prior))["skills"]
        assert not (
            await search_resources(svc, OTHER, ResourceSearch(kind="skill"))
        ).items
        assert not await s.scalar(text("select count(*) from workbench_calls"))
        assert not await s.scalar(text("select to_regclass('workbench_tool_grants')"))
    _, _, new = await seed(db, root="/home/u/research/guides")
    async with db() as s:
        repo = WorkbenchRepository(s)
        selection = await service(repo).choices.selection(OWNER, new)
        assert set(selection["skills"]) == set(installed)
        assert not selection["tools"]
        assert not await s.scalar(text("select count(*) from workbench_native_grants"))


async def test_platform_publication_changed_or_withdrawn_does_not_switch_implicitly(db):
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        catalog = dict(platform_catalog())
        svc.platform_skills = catalog
        slug = "web-interaction"
        original = catalog[slug]
        first = await confirm(svc, original.offer)
        content = original.content + "\nIndependent release.\n"
        offer = original.offer.model_copy(
            update=dict(
                version="2.0.0", release=2, sha256=sha256(content.encode()).hexdigest()
            )
        )
        catalog[slug] = PublishedSkill(offer, content)
        listing = await resource_catalog.search(
            svc,
            OWNER,
            ResourceSearch.model_validate({"kind": "skill"}),
        )
        [row] = listing.items
        assert row.has_update and row.version == original.offer.version
        req = source(offer)
        [entry] = (await skill_imports.preview(svc, OWNER, req))["candidates"]
        assert entry["comparison"]["current"]["id"] == first["id"]
        with pytest.raises(StaleStateVersion):
            await skill_imports.install(
                svc, OWNER, req.preview_id, decision(entry, "platform")
            )
        catalog.pop(slug)
        with pytest.raises(StaleStateVersion):
            await skill_imports.install(
                svc,
                OWNER,
                req.preview_id,
                decision(entry, "platform", switch=entry["comparison"]["switch"]),
            )
        assert len(await repo.skill_editions(OWNER, first["id"])) == 1
        catalog[slug] = PublishedSkill(offer, content + "tampered")
        with pytest.raises(StaleStateVersion):
            await confirm(svc, offer)
        catalog[slug] = PublishedSkill(offer, content)
        updated = await confirm(svc, offer)
        assert updated["id"] != first["id"]
        assert (
            await svc.library.installed_instructions(OWNER, first["id"])
        ) == original.content
        assert (
            await svc.library.installed_instructions(OWNER, updated["id"])
        ) == content
        assert (
            await search_resources(svc, OWNER, ResourceSearch(kind="skill"))
        ).total == 1
        assert not await s.scalar(text("select count(*) from workbench_calls"))


def test_incomplete_publication_is_excluded_without_losing_other_guides(monkeypatch):
    from app.infrastructure.workbench import platform_skills

    web, desktop = platform_skills.RELEASES
    broken = (*web[:-1], "f" * 64)
    monkeypatch.setattr(platform_skills, "RELEASES", (broken, desktop))
    assert list(platform_skills.platform_catalog.__wrapped__()) == [
        "desktop-interaction"
    ]
