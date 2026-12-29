"""The update checker can observe public metadata. It cannot activate a release."""

import asyncio
from uuid import uuid4

from sqlalchemy import text
from test_capabilities_db import OWNER, service
from test_skill_imports_db import decision, request
from test_skill_installation import CONTENT, archive
from test_workbench_ledger_db import db as db

from app.application.workbench import skill_changes, skill_imports, skill_versions
from app.application.workbench.resource_catalog import search as search_resources
from app.application.workbench.skill_checks import check_source
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.resource_catalog import ResourceSearch
from app.domain.workbench.skill_changes import SkillChange
from app.infrastructure.workbench.repository import WorkbenchRepository

URL = "https://github.com/isolated/watch"


class Repository:
    revision = "a"
    marker: str | None = None
    fail = False
    missing = False
    reads = 0

    async def fetch(self, url):
        assert url == URL
        self.reads += 1
        if self.fail:
            raise CapabilityError("offline")
        files = {"test/a/SKILL.md": CONTENT + self.revision}
        if not self.missing:
            files["test/b/SKILL.md"] = CONTENT + "second"
        return dict(
            repository=url,
            prefix="",
            commit=self.revision * 40,
            archive=archive(files, commit=self.marker or self.revision * 40),
        )


async def install(svc, path):
    req = request("repository", url=URL)
    page = await skill_imports.preview(svc, OWNER, req)
    item = next(i for i in page["candidates"] if i["path"] == path)
    assert item.get("comparison") is None
    return await skill_imports.install(svc, OWNER, req.preview_id, decision(item))


async def decide(svc, asset, action):
    aid = asset["id"]
    before, _, _ = await skill_changes.preview(svc, OWNER, aid, action)
    return await skill_changes.change(
        svc,
        OWNER,
        aid,
        SkillChange(
            operation_id=uuid4(),
            action=action,
            pin=before.pin,
            target=before.target,
            basis=before.basis,
        ),
    )


async def due(repo):
    async with repo.transaction():
        await repo.session.execute(
            text("update workbench_skill_installations set due_at=now() where tracking")
        )


async def test_grouped_check_records_only_metadata_and_retains_last_success(db):
    source = Repository()
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        svc.skill_source = source
        first = await install(svc, "a")
        second = await install(svc, "b")
        source.revision = "b"
        source.reads = 0
        assert await check_source(repo, source) == 2
        assert await check_source(repo, source) == 0
        assert source.reads == 1
        rows = (await search_resources(svc, OWNER, ResourceSearch(kind="skill"))).items
        assert [str(r.id) for r in rows if r.has_update] == [first["id"]]
        initial = skill_versions.history(await repo.skill_editions(OWNER, first["id"]))
        assert initial["observation"]["commit"] == "b" * 40
        assert initial["editions"][0]["source"]["commit"] == "a" * 40
        assert initial["pin"]["revision"] == 1
        source.marker = "e" * 40
        await due(repo)
        assert await check_source(repo, source) == 2
        mismatch = skill_versions.history(await repo.skill_editions(OWNER, first["id"]))
        assert mismatch["observation"]["issue"] == "invalid"
        assert (
            mismatch["observation"]["last_success"]
            == initial["observation"]["last_success"]
        )
        assert mismatch["pin"] == initial["pin"]
        source.marker = None
        source.fail = True
        await due(repo)
        assert await check_source(repo, source) == 2
        failed = skill_versions.history(await repo.skill_editions(OWNER, first["id"]))
        assert (
            failed["observation"]["last_success"]
            == initial["observation"]["last_success"]
        )
        assert failed["observation"]["issue"] == "unavailable"
        assert failed["pin"] == initial["pin"]
        source.fail = False
        source.missing = True
        await due(repo)
        assert await check_source(repo, source) == 2
        deleted = skill_versions.history(await repo.skill_editions(OWNER, second["id"]))
        assert deleted["observation"]["issue"] == "missing"
        assert len(await repo.capability_assets(OWNER)) == 2
        assert not await session.scalar(text("select count(*) from workbench_calls"))


async def test_reject_late_result_after_unfollow_disable_and_uninstall(db):
    source = Repository()
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        svc.skill_source = source
        first = await install(svc, "a")
    started = asyncio.Event()
    resume = asyncio.Event()

    class Slow(Repository):
        async def fetch(self, url):
            started.set()
            await asyncio.wait_for(resume.wait(), 10)
            return await super().fetch(url)

    async with db() as monitor, db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        reader = WorkbenchRepository(monitor)
        for action, restore in [
            ("unfollow", "follow"),
            ("disable", "enable"),
            ("remove", None),
        ]:
            started.clear()
            resume.clear()
            task = asyncio.create_task(check_source(reader, Slow()))
            await asyncio.wait_for(started.wait(), 10)
            assert await check_source(repo, source) == 0
            await decide(svc, first, action)
            resume.set()
            assert await task == 0
            assert await check_source(reader, source) == 0
            if restore:
                await decide(svc, first, restore)
        assert not await session.scalar(
            text(
                "select count(*) from workbench_skill_installations where tracking or checked_at is not null or checking is not null"
            )
        )
