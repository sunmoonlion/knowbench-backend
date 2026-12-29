"""The impact of a Skill decision follows confirmed plan steps, not the task cursor."""

import json
from uuid import uuid4

import pytest
from method_plan_fixtures import catalog
from skill_import_fixture import decide_example
from sqlalchemy import text
from test_capabilities_db import OWNER, service
from test_method_plans_db import accept, planned_attempt, task
from test_resource_decisions_db import command
from test_skill_versions_db import install
from test_workbench_ledger_db import db as db

from app.application.workbench import skill_changes
from app.application.workbench.resource_permissions import (
    decide_resource,
    resource_page,
)
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.skill_changes import SkillChange
from app.infrastructure.workbench.repository import WorkbenchRepository


async def planned_skill(db):
    tid, sid = await task(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        skill = await install(service(repo))
        pack = catalog().model_dump(mode="json")
        for unit in pack["method_units"]:
            step = unit["contract"]
            if step["step_id"] in ("inspect", "report"):
                step["managed_capabilities"] = {
                    "skills": [
                        dict(
                            name=skill["name"],
                            version="1",
                            digest=skill["detail"]["digest"],
                        )
                    ],
                    "tools": [],
                }
        async with repo.transaction():
            await session.execute(
                text(
                    "UPDATE workbench_tasks SET pack_snapshot=cast(:p as jsonb),pack_digest=:d WHERE id=:id"
                ),
                {"p": json.dumps(pack), "d": "sha256:" + digest(pack), "id": tid},
            )
    await accept(db, tid, *await planned_attempt(db, tid))
    async with db() as session:
        svc = service(WorkbenchRepository(session))
        assert await svc.turns.hold_method(OWNER, sid)
        [group] = (await resource_page(svc, OWNER, tid)).requests
        assert group.suggested.skills == [skill["id"]]
        assert [p.step_id for p in group.paths] == ["inspect_1", "report_1"]
    return tid, sid, skill["id"], group


async def test_decision_rechecks_each_selected_step_even_if_the_cursor_did_not_move(db):
    tid, sid, asset, group = await planned_skill(db)
    async with db() as session:
        svc = service(WorkbenchRepository(session))
        first, second = group.paths
        await decide_resource(svc, OWNER, tid, command(group, "grant", second))
        before, _, _ = await skill_changes.preview(svc, OWNER, asset, "disable")
        stale = SkillChange(
            pin=before.pin,
            operation_id=uuid4(),
            action="disable",
            target=before.target,
            basis=before.basis,
        )
        [current] = (await resource_page(svc, OWNER, tid)).requests
        await decide_resource(svc, OWNER, tid, command(current, "grant", first))
        with pytest.raises(StaleStateVersion):
            await skill_changes.change(svc, OWNER, asset, stale)
        assert [(str(u.session_id), str(u.task_id), u.step) for u in before.uses] == [
            (sid, tid, "汇总 · report_1")
        ]
        both, _, _ = await skill_changes.preview(svc, OWNER, asset, "disable")
        assert [u.step for u in both.uses] == ["核对 · inspect_1", "汇总 · report_1"]
        assert {u.status for u in both.uses} == {"selected"}
        [current] = (await resource_page(svc, OWNER, tid)).requests
        await decide_resource(svc, OWNER, tid, command(current, "withdraw", second))
        after, _, _ = await skill_changes.preview(svc, OWNER, asset, "disable")
        assert [u.step for u in after.uses] == ["核对 · inspect_1"]
        await decide_example(svc, OWNER, asset, "disable")
        enable, _, _ = await skill_changes.preview(svc, OWNER, asset, "enable")
        assert [(u.step, u.status) for u in enable.uses] == [
            ("核对 · inspect_1", "review_required")
        ]
        await decide_example(svc, OWNER, asset, "enable")
        [reopened] = (await resource_page(svc, OWNER, tid)).requests
        assert [p.status for p in reopened.paths] == ["unavailable", "withdrawn"]
        assert not (await svc.repo.get_task(tid))["active_attempt_id"]
        assert all(
            c["kind"] == "method" for c in await svc.repo.list_task_calls(OWNER, tid)
        )
        refreshed, _, _ = await skill_changes.preview(svc, OWNER, asset, "disable")
        assert [u.status for u in refreshed.uses] == ["review_required"]
        await decide_resource(svc, OWNER, tid, command(reopened, "grant", first))
        [checked] = (await resource_page(svc, OWNER, tid)).requests
        assert [p.status for p in checked.paths] == ["active", "withdrawn"]


async def test_withdrawal_excludes_historical_skills_and_preserves_the_decision(db):
    tid, _, asset, group = await planned_skill(db)
    async with db() as session:
        svc = service(WorkbenchRepository(session))
        await decide_resource(svc, OWNER, tid, command(group, "grant", *group.paths))
        [both] = (await resource_page(svc, OWNER, tid)).requests
        await decide_resource(svc, OWNER, tid, command(both, "withdraw", *both.paths))
        review, _, _ = await skill_changes.preview(svc, OWNER, asset, "remove")
        assert not review.uses
        assert len(await svc.repo.resource_decisions(OWNER, tid)) == 2


async def test_new_authorization_cannot_reuse_old_preview_and_done_steps_are_excluded(
    db,
):
    tid, _, asset, group = await planned_skill(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        await decide_resource(svc, OWNER, tid, command(group, "grant", *group.paths))
        before, _, _ = await skill_changes.preview(svc, OWNER, asset, "disable")
        for action in ("withdraw", "grant"):
            [current] = (await resource_page(svc, OWNER, tid)).requests
            await decide_resource(
                svc, OWNER, tid, command(current, action, current.paths[0])
            )
        after, _, _ = await skill_changes.preview(svc, OWNER, asset, "disable")
        assert after.uses == before.uses and after.basis != before.basis
        async with repo.transaction():
            row = await repo.get_task(tid)
            await repo.cas_task(
                tid, expected_version=row["state_version"], current_step=1
            )
        remaining, _, _ = await skill_changes.preview(svc, OWNER, asset, "disable")
        assert [u.step for u in remaining.uses] == ["汇总 · report_1"]
        async with repo.transaction():
            await session.execute(
                text(
                    "UPDATE workbench_tasks SET cancel_requested_at=now() WHERE id=:id"
                ),
                {"id": tid},
            )
        cancelled, _, _ = await skill_changes.preview(svc, OWNER, asset, "disable")
        assert not cancelled.uses
