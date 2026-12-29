"""A Skill references fulfillment checks by version, never by name or availability."""

import json
from uuid import uuid4

import pytest
from program_control_fixture import command_for, empty_workshop
from pydantic import ValidationError
from skill_import_fixture import BASE
from test_capabilities_db import service
from test_fulfillment_example import program
from test_program_assistance_db import browser
from test_skill_imports_db import decision, request
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db
from tool_invocation_support import read_skill

from app.application.workbench import program_controls as controls
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.registry_sources import RegisteredSource
from app.domain.workbench.skill_installation import metadata
from app.infrastructure.workbench.repository import WorkbenchRepository


async def register(db, owner=OWNER, prior=None, *, example=program):
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            row = await repo.register_direct_revision(
                owner,
                prior.source_id if prior else uuid4(),
                prior.version + 1 if prior else 1,
                example(),
            )
            return RegisteredSource.model_validate(row).program_pin()


def use(pin, **changes):
    return (
        pin.model_dump(mode="json")
        | {
            "entry": "fulfillment.py",
            "trigger": None,
            "purpose": "核对各仓退货、部分签收和超卖",
        }
        | changes
    )


def content(*items):
    return (
        "---\nname: 核对履约\ndescription: 按仓出具核对表\nversion: 1\nprogram_requirements: "
        + json.dumps(items, ensure_ascii=False)
        + "\n---\n按获准范围补查退货。"
    )


async def disable(db, pin):
    async with db() as s:
        repo = WorkbenchRepository(s)
        cmd = await command_for(
            repo,
            OWNER,
            ProgramTarget(**pin.model_dump(exclude={"contract_digest"})),
            "disable",
        )
        await controls.change(service(repo), OWNER, cmd, workshop=empty_workshop)


async def test_exact_matches_stale_manual_choices_and_identity_isolation(db):
    _, _, sid = await seed(db)
    first = await register(db)
    later = await register(db, prior=first)
    other = await register(db, OTHER)
    same_name = await register(db)
    changed = await register(db)
    missing = use(other)
    needs = [
        use(first),
        use(later, contract_digest="sha256:" + "0" * 64),
        use(changed, digest="sha256:" + "a" * 64),
        missing,
    ]
    preview = request("markdown", content=content(*needs))
    path = f"{BASE}/{preview.preview_id}"
    async with browser(db) as client:
        result = await client.post(BASE, json=preview.model_dump(mode="json"))
        assert result.status_code == 200, result.text
        data = result.json()
        assert len(data["program_options"]) == 4
        assert str(other.source_id) not in json.dumps(data["program_options"])
        assert "input_schema" not in result.text and "def reconcile" not in result.text
        [candidate] = data["candidates"]
        assert candidate["program_requirements"] == needs
        assert [m["status"] for m in candidate["program_status"]] == [
            "matched",
            "different",
            "different",
            "unavailable",
        ]
        assert candidate["program_status"][0]["name"] == program().name
        assert all(not m["name"] for m in candidate["program_status"][1:])
        body = decision(candidate, "markdown", program_requirements=needs).model_dump(
            mode="json"
        )
        extra = use(same_name)
        for invalid in [
            needs[:-1],
            needs + [use(same_name, contract_digest=needs[1]["contract_digest"])],
            [use(first, purpose="替换用途"), *needs[1:]],
        ]:
            assert (
                await client.post(
                    path + "/confirm", json=body | {"program_requirements": invalid}
                )
            ).status_code == 409
        await disable(db, same_name)
        assert (
            await client.post(
                path + "/confirm", json=body | {"program_requirements": needs + [extra]}
            )
        ).status_code == 409
        await disable(db, first)
        page = (await client.get(path)).json()
        assert len(page["program_options"]) == 2
        assert page["candidates"][0]["program_status"][0]["status"] == "unavailable"
        saved = await client.post(path + "/confirm", json=body)
        assert saved.status_code == 201, saved.text
        asset = saved.json()
        assert asset["detail"]["program_requirements"] == [
            dict(r, origin="declared") for r in needs
        ]
        assert "program_status" not in asset["detail"]
        assert (await client.post(path + "/confirm", json=body)).json() == asset
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        view = await svc.library.installation(
            OWNER, "skill", asset["id"], asset["revision"]
        )
        assert view["asset"]["detail"]["program_status"][0]["status"] == "unavailable"
        assert (
            view["history"]["editions"][0]["program_requirements"]
            == asset["detail"]["program_requirements"]
        )
        assert not (await svc.choices.selection(OWNER, sid))["skills"]


async def test_live_read_rechecks_disable_without_regrant_or_code(db):
    await seed(db)
    pin = await register(db)
    foreign = await register(db, OTHER)
    target = ProgramTarget(**pin.model_dump(exclude={"contract_digest"}))
    async with db() as s:
        repo = WorkbenchRepository(s)
        before = await command_for(repo, OWNER, target, "disable")
    req = request("markdown", content=content())
    path = f"{BASE}/{req.preview_id}/confirm"
    async with browser(db) as client:
        [candidate] = (
            await client.post(BASE, json=req.model_dump(mode="json"))
        ).json()["candidates"]
        body = decision(
            candidate, "markdown", program_requirements=[use(foreign)]
        ).model_dump(mode="json")
        assert (await client.post(path, json=body)).status_code == 409
        res = await client.post(path, json=body | {"program_requirements": [use(pin)]})
        assert res.status_code == 201, res.text
        asset = res.json()
        assert asset["detail"]["program_requirements"] == [
            dict(use(pin), origin="confirmed")
        ]
    from app.domain.workbench.errors import StaleStateVersion

    async with db() as s:
        repo = WorkbenchRepository(s)
        impact = await controls.preview(repo, OWNER, target, workshop=empty_workshop)
        assert (
            impact.impact.uses
            and impact.impact.uses.skill_editions == 1
            and "skill_editions" in impact.deletion_blocks
            and "delete" not in impact.allowed
            and impact.impact.uses.sessions == 0
            and impact.impact.uses.discovery == ("chat", "work")
            and impact.impact_digest != before.impact_digest
        )
        with pytest.raises(StaleStateVersion):
            await controls.change(service(repo), OWNER, before, workshop=empty_workshop)
    _, _, sid = await seed(db, root="/home/u/research/fulfillment")
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        status = await svc.choices.selection(OWNER, sid)
        assert (
            status["available_skills"][0]["detail"]["program_status"][0]["status"]
            == "matched"
        )
        route = (
            f"/api/workbench/method-skill-center/sources/{pin.source_id}/1/references"
        )
        params = {"digest": pin.digest}
        async with browser(db) as client:
            response = await client.get(route, params=params)
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["total"] == 2
            session, skill = data["items"]
            assert session["kind"] == "session" and session["id"] == str(sid)
            assert session["via_kind"] == "skill" and session["via_id"] == asset["id"]
            current = await controls.preview(
                svc.repo, OWNER, target, workshop=empty_workshop
            )
            assert current.impact.uses and current.impact.uses.sessions == 1
            assert current.impact_digest != impact.impact_digest
            assert skill["kind"] == "skill" and skill["id"] == asset["id"]
            assert skill["defaults"] == ["chat", "work"]
            assert (
                "def reconcile" not in response.text and "SKILL.md" not in response.text
            )
            assert (
                await client.get(route, params=params | {"page": 2})
            ).status_code == 409
            assert (
                await client.get(route, params={"digest": "sha256:" + "0" * 64})
            ).status_code == 404
        async with browser(db, OTHER) as client:
            assert (await client.get(route, params=params)).status_code == 404
        prepared = await svc.turns.prepare(OWNER, sid)
        assert '"unmatched_program_dependencies": 0' in prepared["inputs"][0]["text"]
        token = prepared["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
        await disable(db, pin)
        data = await read_skill(
            svc, sid, token, {"skill_id": asset["id"], "path": "SKILL.md"}
        )
        assert data["program_dependencies"] == [
            dict(use(pin), origin="confirmed", status="unavailable", name=None)
        ]
        assert not data[
            "connection_dependencies"
        ] and "def reconcile" not in json.dumps(data)


async def test_reject_ambiguous_or_forged_requirements(db):
    await seed(db)
    pin = await register(db)
    for bad in (
        [use(pin)] * 2,
        [use(pin), use(pin, trigger="另需", digest="sha256:" + "a" * 64)],
        [use(pin, trigger=" ")],
        [{k: v for k, v in use(pin).items() if k != "trigger"}],
        [{k: v for k, v in use(pin).items() if k != "entry"}],
        [use(pin, version=True)],
        [use(pin, origin="confirmed")],
        [use(pin, connection_id=str(uuid4()))],
        [use(pin, purpose=" ")],
    ):
        with pytest.raises(CapabilityError):
            metadata(content(*bad), repository=False)
        with pytest.raises(ValidationError):
            decision(
                dict(path="", digest="f" * 64), "markdown", program_requirements=bad
            )
    with pytest.raises(CapabilityError):
        metadata(
            content(use(pin)).replace('"version": 1', '"version": 2,"version": 1'),
            repository=False,
        )


async def test_distinct_uses_of_multiple_entries_do_not_duplicate_versions(db):
    from test_fulfillment_example import multiple_entries

    await seed(db)
    pin = await register(db, example=multiple_entries)
    needs = [
        use(pin, entry="function:fulfillment", trigger="要求逐笔核对时"),
        use(pin, entry="function:fulfillment", trigger="出现退货时"),
        use(pin, entry="cli"),
        use(pin, entry="fulfillment.py"),
    ]
    req = request("markdown", content=content(*needs))
    async with browser(db) as client:
        result = await client.post(BASE, json=req.model_dump(mode="json"))
        assert result.status_code == 200, result.text
        data = result.json()
        assert {o["entry"] for o in data["program_options"]} == {
            "function:fulfillment",
            "script_file",
            "cli",
        }
        item = data["candidates"][0]
        assert [m["status"] for m in item["program_status"]] == ["matched"] * 3 + [
            "different"
        ]
        body = decision(item, "markdown", program_requirements=needs)
        saved = await client.post(
            f"{BASE}/{req.preview_id}/confirm", json=body.model_dump(mode="json")
        )
        assert saved.status_code == 201, saved.text
        route = (
            f"/api/workbench/method-skill-center/sources/{pin.source_id}/1/references"
        )
        refs = (await client.get(route, params={"digest": pin.digest})).json()
        assert refs["total"] == 1
        assert refs["items"][0]["skill_uses"] == [
            {k: r[k] for k in ("entry", "purpose", "trigger")} for r in needs
        ]


async def test_program_usage_migration_preserves_old_reads_and_blocks_ambiguous_writes(
    db,
):
    import runpy
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError, IntegrityError

    from app.application.workbench.skill_programs import programs_for
    from app.domain.workbench.skill_programs import EditionProgram

    def migrate(sync, direction):
        script = (
            Path(__file__).resolve().parents[1]
            / "alembic/versions/20261230_0168_skill_program_uses.py"
        )
        with Operations.context(MigrationContext.configure(sync.connection())):
            runpy.run_path(str(script))[direction]()

    await seed(db)
    pin = await register(db)
    req = request("markdown", content=content())
    async with browser(db) as client:
        candidate = (await client.post(BASE, json=req.model_dump(mode="json"))).json()[
            "candidates"
        ][0]
        saved = await client.post(
            f"{BASE}/{req.preview_id}/confirm",
            json=decision(candidate, "markdown").model_dump(mode="json"),
        )
        assert saved.status_code == 201
        asset = saved.json()
    need = dict(use(pin), origin="confirmed")
    old = {k: v for k, v in need.items() if k not in ("entry", "trigger")}
    async with db() as s:

        async def change(uses):
            await s.execute(
                text(
                    """UPDATE workbench_capability_assets SET detail=jsonb_set(detail,'{program_requirements}',CAST(:uses AS jsonb)) WHERE id=:id"""
                ),
                dict(uses=json.dumps(uses), id=asset["id"]),
            )

        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await s.run_sync(migrate, "downgrade")
            await change([old])
            await s.run_sync(migrate, "upgrade")
            past = await repo.capability_asset(OWNER, asset["id"])
            assert past["detail"]["program_requirements"] == [old]
            assert EditionProgram.model_validate(old).model_dump(
                mode="json", exclude_unset=True
            ) == dict(old, entry=None, trigger=None)
            catalog = await programs_for(repo, OWNER, [past])
            assert catalog.matches(past["detail"])[0]["status"] == "review"
            for invalid in [
                [dict(old, purpose="别的用途")],
                [need, need],
                [need, dict(need, digest="sha256:" + "a" * 64, trigger="退货时")],
            ]:
                with pytest.raises(IntegrityError):
                    async with s.begin_nested():
                        await change(invalid)
            await change([need, dict(need, trigger="退货时")])
            with pytest.raises(DBAPIError, match="Preserve Skill program"):
                async with s.begin_nested():
                    await s.run_sync(migrate, "downgrade")
