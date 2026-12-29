"""The current installation can move without rewriting sessions or frozen sources."""

import pytest
from sqlalchemy import text
from test_capabilities_db import OTHER, OWNER, service
from test_skill_imports_db import decision, request
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed

from app.application.workbench import skill_imports, skill_versions
from app.application.workbench.resource_catalog import search as search_resources
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.resource_catalog import ResourceSearch
from app.domain.workbench.skill_installation import SkillPin
from app.infrastructure.workbench.repository import WorkbenchRepository


async def draft(svc, version="1", source=None):
    content = (
        f"---\nname: 核验\nversion: {version}\ndescription: Verify\n---\nTask {version}"
    )
    req = request(content=content)
    if source:
        editions = await svc.repo.skill_editions(OWNER, source["id"])
        req.update = SkillPin.model_validate(skill_versions.history(editions)["pin"])
    page = await skill_imports.preview(svc, OWNER, req)
    [candidate] = page["candidates"]
    body = decision(
        candidate, "written", switch=(candidate.get("comparison") or {}).get("switch")
    )
    return req.preview_id, body


async def install(svc, version="1", source=None):
    preview_id, body = await draft(svc, version, source)
    return await skill_imports.install(svc, OWNER, preview_id, body)


async def test_preview_and_switch_compare_current_and_keep_snapshots(db):
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        first = await install(svc)
        twin = await install(svc)
        preview, body = await draft(svc, "2", first)
        stale, other = await draft(svc, "3", first)
        assert body.switch is not None
        assert body.switch.pin.asset_id.hex == first["id"].replace("-", "")
    _, _, old = await seed(db, kind="work", root="/home/u/research/first")
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        with pytest.raises(NotFound):
            await repo.skill_editions(OTHER, first["id"])
        for change in (None, body.switch.model_copy(update={"difference": "0" * 64})):
            with pytest.raises(StaleStateVersion):
                await skill_imports.install(
                    svc, OWNER, preview, body.model_copy(update={"switch": change})
                )
        second = await skill_imports.install(svc, OWNER, preview, body)
        assert await skill_imports.install(svc, OWNER, preview, body) == second
        with pytest.raises(StaleStateVersion):
            await skill_imports.install(svc, OWNER, stale, other)
        assert set((await svc.choices.selection(OWNER, old))["skills"]) == {
            first["id"],
            twin["id"],
        }
        assert {
            str(i.id)
            for i in (
                await search_resources(svc, OWNER, ResourceSearch(kind="skill"))
            ).items
        } == {
            second["id"],
            twin["id"],
        }
        assert (await svc.library.installed_instructions(OWNER, first["id"])).endswith(
            "Task 1"
        )
        assert (await svc.library.installed_instructions(OWNER, second["id"])).endswith(
            "Task 2"
        )
    _, _, new = await seed(db, kind="work", root="/home/u/research/second")
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        assert set((await svc.choices.selection(OWNER, new))["skills"]) == {
            second["id"],
            twin["id"],
        }
        original = await install(svc, "1", second)
        assert original["id"] == first["id"]
        assert set((await svc.choices.selection(OWNER, new))["skills"]) == {
            second["id"],
            twin["id"],
        }
        assert len(await svc.repo.skill_editions(OWNER, first["id"])) == 2
        assert (
            await s.scalar(text("select count(*) from workbench_skill_decisions")) == 2
        )
        assert await s.scalar(text("select count(*) from workbench_calls")) == 0
    _, _, third = await seed(db, kind="work", root="/home/u/research/third")
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        assert set((await svc.choices.selection(OWNER, third))["skills"]) == {
            first["id"],
            twin["id"],
        }


async def test_old_receipt_lookup_cannot_reapply_or_replace_a_decision(db):
    from uuid import uuid4

    from app.application.workbench import skill_changes
    from app.domain.workbench.capabilities import CapabilityError
    from app.domain.workbench.errors import IdempotencyConflict
    from app.domain.workbench.skill_changes import SkillChange

    async def review(svc, asset, action, target=None):
        result, _, _ = await skill_changes.preview(
            svc, OWNER, asset["id"], action, target and target["id"]
        )
        return result, SkillChange(
            action=action,
            target=result.target,
            pin=result.pin,
            basis=result.basis,
            operation_id=uuid4(),
        )

    async with db() as session:
        svc = service(WorkbenchRepository(session))
        first = await install(svc)
        twin = await install(svc)
        next_version = await install(svc, "2", first)
        prior, old = await review(svc, next_version, "disable")
        assert not prior.sessions and not prior.uses
        with pytest.raises(CapabilityError) as cross:
            await review(svc, next_version, "switch", twin)
        assert "retained edition" in str(cross.value)
    _, _, sid = await seed(db, kind="work", root="/home/u/research/check")
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        with pytest.raises(StaleStateVersion):
            await skill_changes.change(svc, OWNER, next_version["id"], old)
        impact, move = await review(svc, next_version, "switch", first)
        [selection] = impact.sessions
        assert (
            str(selection.session_id) == sid
            and selection.mode == "auto"
            and selection.version == "2"
        )
        assert not impact.uses
        receipt = await skill_changes.change(svc, OWNER, next_version["id"], move)
        assert receipt and str(receipt.asset_id) == first["id"]
        assert (await skill_changes.receipt(repo, OWNER, move.operation_id)) == receipt
        with pytest.raises(NotFound):
            await skill_changes.receipt(repo, OTHER, move.operation_id)
        assert (
            await skill_changes.change(svc, OWNER, next_version["id"], move)
        ) == receipt
        with pytest.raises(IdempotencyConflict):
            await skill_changes.change(
                svc,
                OWNER,
                next_version["id"],
                move.model_copy(update={"action": "remove"}),
            )
        impact, stop = await review(svc, first, "disable")
        assert impact.sessions == [selection]
        await skill_changes.change(svc, OWNER, first["id"], stop)
        assert {r["status"] for r in await repo.skill_editions(OWNER, first["id"])} == {
            "disabled"
        }
        assert (await repo.capability_asset(OWNER, twin["id"]))["status"] == "active"
        assert {"ref": next_version["id"], "code": "skill_unavailable"} in (
            await svc.choices.selection(OWNER, sid)
        )["issues"]
        _, retained = await review(svc, first, "switch", next_version)
        await skill_changes.change(svc, OWNER, first["id"], retained)
        versions = await repo.skill_editions(OWNER, first["id"])
        assert skill_versions.current(versions)["id"] == next_version["id"]
        assert all(row["status"] == "disabled" for row in versions)
        _, remove = await review(svc, next_version, "remove")
        await skill_changes.change(svc, OWNER, next_version["id"], remove)
        assert await skill_changes.receipt(repo, OWNER, move.operation_id) == receipt
        with pytest.raises(NotFound):
            await review(svc, first, "enable")
        assert [
            str(r.id)
            for r in (
                await search_resources(svc, OWNER, ResourceSearch(kind="skill"))
            ).items
        ] == [twin["id"]]
        assert not await session.scalar(text("select count(*) from workbench_calls"))


async def test_reviewed_tool_still_opens_original_instructions_after_switch(db):
    from skill_import_fixture import decide_example
    from test_formal_instruction_db import ARGS, ENTRY
    from test_formal_instruction_db import install as install_trial

    from app.application.workbench.formal_methods import FormalMethods
    from app.domain.workbench.capabilities import CapabilityError

    license, req, asset = await install_trial(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        trial = FormalMethods(repo, source_licenses=(license,))
        replacement = await install(svc, "2", asset)
        assert (
            await svc.library.installed_instructions(OWNER, replacement["id"])
        ) != ENTRY
        assert (
            await trial.prepare_instruction_trial(
                "author", req.run_id, ARGS, caller="knowlab"
            )
        ) == (req, ENTRY)
        await decide_example(svc, OWNER, replacement["id"], "disable")
        with pytest.raises(CapabilityError, match="Installed source changed"):
            await trial.prepare_instruction_trial(
                "author", req.run_id, ARGS, caller="knowlab"
            )


async def test_racing_versions_and_repository_identity(db):
    import asyncio

    from test_skill_installation import COMMIT, CONTENT, archive

    class Source:
        commit = COMMIT

        async def fetch(self, url):
            files = {"root/example/SKILL.md": CONTENT + self.commit}
            return dict(
                repository=url,
                prefix="",
                archive=archive(files, commit=self.commit),
                commit=self.commit,
            )

    remote = Source()
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        svc.skill_source = remote
        url = "https://github.com/isolated/review"
        source = request("repository", url=url)
        [one] = (await skill_imports.preview(svc, OWNER, source))["candidates"]
        first = await skill_imports.install(
            svc, OWNER, source.preview_id, decision(one)
        )
        remote.commit = "b" * 40
        two = request("repository", url=url)
        [new] = (await skill_imports.preview(svc, OWNER, two))["candidates"]
        assert new["comparison"]["current"]["id"] == first["id"]
        with pytest.raises(StaleStateVersion):
            await skill_imports.install(svc, OWNER, two.preview_id, decision(new))
        move = decision(new, switch=new["comparison"]["switch"])
        prior = SkillPin.model_validate(new["comparison"]["switch"]["pin"])
        alt = request("repository", url=url)
        alt.update = prior
        [candidate] = (await skill_imports.preview(svc, OWNER, alt))["candidates"]
        other = decision(candidate, switch=candidate["comparison"]["switch"])
        wrong = request("written", content="replace")
        wrong.update = prior
        with pytest.raises(StaleStateVersion):
            await skill_imports.preview(svc, OWNER, wrong)
        assert len(await svc.repo.skill_editions(OWNER, first["id"])) == 1

    async def submit(source, body):
        async with db() as session:
            service_instance = service(WorkbenchRepository(session))
            service_instance.skill_source = remote
            try:
                return await skill_imports.install(
                    service_instance, OWNER, source.preview_id, body
                )
            except StaleStateVersion:
                return None

    both = await asyncio.gather(submit(two, move), submit(alt, other))
    [success] = [a for a in both if a]
    assert success["detail"]["source"]["commit"] == remote.commit
    async with db() as s:
        entries = await WorkbenchRepository(s).skill_editions(OWNER, first["id"])
        assert len(entries) == 2
        assert skill_versions.current(entries)["id"] == success["id"]
        assert (
            await s.scalar(text("select count(*) from workbench_skill_decisions"))
        ) == 1
