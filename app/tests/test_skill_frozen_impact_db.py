"""A frozen tool keeps its original Skill even if a later edition is current."""

from base64 import b64decode
from uuid import uuid4

import pytest
from formal_recursive_support import parent_request
from test_capabilities_db import OWNER
from test_formal_execution_db import approve, settle, status
from test_formal_script_execution_db import (
    SOURCE,
    Executor,
    collect_script,
    mixed_expert,
    script_setup,
)
from test_skill_package import archive
from test_skill_package_db import package
from test_workbench_ledger_db import db as db

from app.application.workbench import skill_changes, skill_imports, skill_versions
from app.application.workbench.formal_test_runs import FormalExecutions
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.skill_changes import SkillChange
from app.domain.workbench.skill_installation import SkillPin
from app.infrastructure.workbench.repository import WorkbenchRepository


class CheckBytes(Executor):
    async def start(self, owner, run, body):
        files = {item["path"]: b64decode(item["data_base64"]) for item in body["files"]}
        assert files[body["path"]] == SOURCE.encode()
        await super().start(owner, run, body)


async def replace_current(svc, original):
    other = package(
        archive(
            {
                "SKILL.md": "New edition",
                "calculate.py": "raise RuntimeError('wrong edition')",
            }
        )
    )
    other.version = "commit-2"
    preview = other.preview()
    rows = await svc.repo.skill_editions(OWNER, original)
    preview.update = SkillPin.model_validate(skill_versions.history(rows)["pin"])
    page = await skill_imports.preview(svc, OWNER, preview)
    confirmation = other.confirm(page)
    confirmation = type(confirmation).model_validate(
        {
            **confirmation.model_dump(),
            "switch": page["candidates"][0]["comparison"]["switch"],
        }
    )
    return (await skill_imports.install(svc, OWNER, other.preview_id, confirmation))[
        "id"
    ]


async def test_nested_skill_impact_tracks_next_step_and_each_real_call_once(db):
    executor = CheckBytes()
    expert, child, leaves, factory, conductor = await mixed_expert(
        db, "success", executor=executor
    )
    script = leaves[1]
    original = str(script.draft.source.asset_id)
    req = parent_request(expert, [child], depth=3, expansions=5, steps=4)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = factory(repo)
        current = await replace_current(svc, original)
        assert current != original
        before, _, _ = await skill_changes.preview(svc, OWNER, current, "disable")
        assert not before.uses
        assert [(m.method_id, str(m.asset_id)) for m in before.methods] == [
            (script.reference.method_id, original)
        ]
        await FormalExecutions(repo, svc).accept(req, caller="knowlab")

    async def inspect():
        async with db() as s:
            view, _, _ = await skill_changes.preview(
                factory(WorkbenchRepository(s)), OWNER, current, "disable"
            )
            return view.uses

    executor.calls.clear()
    for name in ("lookup", "calculate", "send"):
        await settle(conductor, req)
        run = await status(db, req, factory)
        uses = await inspect()
        if name == "send":
            assert not uses
        else:
            [use] = uses
            assert str(use.asset_id) == original and use.version == "commit-1"
            assert str(use.task_id) == run["cases"][0]["task_id"]
            assert use.step == "first / calculate"
            if name == "lookup":
                assert use.status == "pinned" and use.call_id is None
                with pytest.raises(StaleStateVersion, match="changed impact"):
                    async with db() as s:
                        await skill_changes.change(
                            factory(WorkbenchRepository(s)),
                            OWNER,
                            current,
                            SkillChange(
                                pin=before.pin,
                                target=before.target,
                                action="disable",
                                basis=before.basis,
                                operation_id=uuid4(),
                            ),
                        )
            else:
                assert (
                    use.status == "awaiting_approval"
                    and str(use.call_id) == run["actions"][0]["call_id"]
                )
        await approve(db, req, factory, run)
        await collect_script(db, factory)
        if name == "calculate":
            [completed] = await inspect()
            assert (
                completed.status == "succeeded"
                and str(completed.call_id) == run["actions"][0]["call_id"]
            )
    await settle(conductor, req)
    assert (await status(db, req, factory))["status"] == "passed"
    assert len(executor.calls) == 1
    assert not await inspect()


@pytest.mark.parametrize("disable", [False, True])
async def test_direct_skill_impact_keeps_one_call_through_switch(db, disable):
    req, factory, conductor, executor = await script_setup(db, CheckBytes())
    assert req.draft.source is not None
    original = str(req.draft.source.asset_id)
    async with db() as s:
        current = await replace_current(factory(WorkbenchRepository(s)), original)
    await conductor.advance(str(req.run_id))
    run = await status(db, req, factory)
    async with db() as s:
        view, _, _ = await skill_changes.preview(
            factory(WorkbenchRepository(s)), OWNER, current, "disable"
        )
        [use] = view.uses
        assert str(use.call_id) == run["actions"][0]["call_id"] and use.step == "direct"
        assert str(use.asset_id) == original and use.status == "awaiting_approval"
        if disable:
            receipt = await skill_changes.change(
                factory(WorkbenchRepository(s)),
                OWNER,
                current,
                SkillChange(
                    pin=view.pin,
                    target=view.target,
                    action="disable",
                    basis=view.basis,
                    operation_id=uuid4(),
                ),
            )
            assert receipt is not None
            assert receipt.uses == receipt.current_uses == [use]
    if disable:
        with pytest.raises(CapabilityError):
            await approve(db, req, factory, run)
        assert not executor.calls
        async with db() as s:
            repo = WorkbenchRepository(s)
            assert "consume" not in await repo.script_budget_entries(str(use.call_id))
            saved = await skill_changes.receipt(repo, OWNER, receipt.operation_id)
            assert saved is not None and saved.uses == [use]
        return
    await approve(db, req, factory, run)
    await collect_script(db, factory)
    await settle(conductor, req)
    assert (await status(db, req, factory))["status"] == "passed"
    assert len(executor.calls) == 1
