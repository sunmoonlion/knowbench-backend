"""The program shown in the conversation, its authorization and its one metered call."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_capabilities_db import OWNER, approval, service
from test_formal_script_execution_db import TARIFF, Executor
from test_program_contracts import program_contract
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed
from tool_invocation_support import observe_capability_call

from app.application.workbench.conversation_programs import search
from app.application.workbench.formal_session_tools import FormalSessionTools
from app.application.workbench.source_tasks import drive_script
from app.domain.workbench.capabilities import SelectionPut
from app.domain.workbench.capability_contract import Call
from app.domain.workbench.registry_sources import SourceDraft
from app.domain.workbench.resource_catalog import ResourceQuery
from app.infrastructure.workbench.repository import WorkbenchRepository


async def program(db, scene, *, with_skill=False):
    _, _, sid = await seed(db, kind=scene)
    executor = Executor()

    def factory(session, *, browser=False):
        svc = service(WorkbenchRepository(session, browser_view=browser))
        svc.script_executor = executor
        svc.operations.script_tariff = TARIFF
        return svc

    async with db() as s:
        svc = factory(s)
        repo = svc.repo
        async with repo.transaction():
            await repo.register_direct_revision(
                OWNER,
                uuid4(),
                1,
                SourceDraft(
                    kind="script",
                    name="履约回单",
                    content="print(1)",
                    program_contract=program_contract(
                        {"to": {"type": "string"}},
                        {"receipt": {"type": "string"}},
                        entry="run.py",
                    ),
                ),
            )
        pick = (await search(repo, OWNER, ResourceQuery(), None)).items[0]
        revisions = {}
        if with_skill:
            from test_skill_imports_db import decision, request
            from test_skill_programs_db import content, use

            from app.application.workbench.skill_imports import install, preview
            from app.domain.workbench.method_capabilities import ProgramPin

            pin = ProgramPin.model_validate(
                pick.pin.model_dump(include=set(ProgramPin.model_fields))
            )
            uses = [
                use(pin, entry="run.py", trigger="仓库要求时", purpose="补交签收"),
                use(pin, entry="run.py", purpose="核对签收"),
            ]
            draft = request("markdown", content=content(*uses))
            candidate = (await preview(svc, OWNER, draft))["candidates"][0]
            skill = await install(
                svc,
                OWNER,
                draft.preview_id,
                decision(candidate, "markdown", program_requirements=uses),
            )
            revisions[skill["id"]] = skill["revision"]
        initial = await svc.choices.selection(OWNER, sid)
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut.model_validate(
                dict(
                    revision=initial["revision"],
                    skill_revisions=revisions,
                    programs=[dict(pick.pin.model_dump(mode="json"), scope="turn")],
                )
            ),
        )
        cfg = (await svc.turns.prepare(OWNER, sid))["config"][
            "mcp_servers.sunmoon_capabilities"
        ]
        token = cfg["http_headers"]["Authorization"].split()[1]
        (key,) = [k for k in cfg["enabled_tools"] if k.startswith("c_program_")]
        args = {"to": "warehouse"}
        if with_skill:
            from tool_invocation_support import read_skill, request_call

            from app.application.workbench.skill_use import PROGRAM_FIELD
            from app.domain.workbench.errors import Forbidden

            read = {"skill_id": next(iter(revisions)), "path": "SKILL.md"}
            one, two = (await read_skill(svc, sid, token, {**read, "limit": 10}))[
                "program_dependencies"
            ]
            assert (
                one["program_tool"] == two["program_tool"] == key
                and one[PROGRAM_FIELD] != two[PROGRAM_FIELD]
            )
            args[PROGRAM_FIELD] = one[PROGRAM_FIELD]
            with pytest.raises(Forbidden, match="complete"):
                await request_call(svc, sid, token, key, args, call_id="partial")
            await read_skill(svc, sid, token, read)
            with pytest.raises(Forbidden, match="original Skill use"):
                await request_call(
                    svc,
                    sid,
                    token,
                    key,
                    {**args, PROGRAM_FIELD: dict(one[PROGRAM_FIELD], use="0" * 64)},
                    call_id="fake",
                )
        meta = await observe_capability_call(svc, sid, key, args)
        runtime = (await svc.gateway.runtime(sid, token))["runtime"]
        assert key in await FormalSessionTools(svc).available(OWNER, runtime)
        req = await svc.actions.request_call(sid, token, key, args, meta=meta)
        assert req == await svc.actions.request_call(sid, token, key, args, meta=meta)
        call = await repo.capability_call(OWNER, req["call_id"])
        assert not executor.calls and not call["task_id"]
        assert call["status"] == "awaiting_approval"
        return sid, factory, executor, call, token


@pytest.mark.parametrize(
    ("scene", "with_skill"), [("chat", False), ("work", False), ("chat", True)]
)
async def test_conversation_program(db, scene, with_skill):
    sid, factory, executor, call, token = await program(
        db, scene, with_skill=with_skill
    )
    cid = call["id"]

    async def accept():
        async with db() as s:
            return await factory(s, browser=True).actions.decide(
                OWNER, cid, approval(call)
            )

    results = await asyncio.gather(accept(), accept(), return_exceptions=True)
    for item in results:
        if isinstance(item, BaseException):
            raise item
    first, repeat = results
    assert isinstance(first, dict) and isinstance(repeat, dict)
    assert first["status"] == repeat["status"] == "pending_dispatch"
    async with db() as s:
        svc = factory(s)
        repo = svc.repo
        task = str(
            (
                await s.execute(
                    text("SELECT id FROM workbench_tasks WHERE idempotency_key=:cid"),
                    dict(cid=cid),
                )
            ).scalar_one()
        )
        await drive_script(svc, task)
        assert executor.calls == [cid]
        await svc.delivery.reconcile_scripts()
        await drive_script(svc, task)
        assert (await repo.get_task(task))["state"] == "SUCCEEDED"
        assert set(await repo.script_budget_entries(cid)) == {
            "reserve",
            "consume",
            "release",
        }
        assert executor.calls == [cid]
        session = await repo.get_session(sid)
        assert session["wheel"] == "user" and not session["active_task_id"]
        assert (await svc.actions.method_call_result(sid, token, cid)) == {
            "call_id": cid,
            "status": "succeeded",
            "result": {"receipt": "warehouse"},
        }
    assert (await accept())["status"] == "succeeded"
    async with db() as s:
        svc = factory(s, browser=True)
        (public,) = await svc.actions.calls(OWNER, sid)
        Call.model_validate(public)
        assert public["business_decision"]["choice"] == "accept"
        assert "token_hash" not in str(public)
        from app.application.workbench.resource_history import detail, history
        from app.domain.workbench.errors import NotFound
        from app.domain.workbench.resource_history import UsageFilters

        with pytest.raises(NotFound):
            await svc.repo.get_task(task, owner_actor_id=OWNER)
        rows = await history(
            svc.repo,
            OWNER,
            UsageFilters.model_validate(
                dict(resource="program", mode="codex", scene=scene)
            ),
        )
        assert rows.total == (3 if with_skill else 1)
        assert rows.matched == len(rows.items) == 1
        item = await detail(svc.repo, OWNER, cid)
        assert str(item.record_id) == cid and item.status == "succeeded"
        assert item.trial_id is None and item.scene == scene
        if with_skill:
            review = public["detail"]["review"]
            assert review["arguments"] == {"to": "warehouse"}
            assert (
                review["skill"]["entry"] == "run.py"
                and review["skill"]["trigger"] == "仓库要求时"
                and review["skill"]["purpose"] == "补交签收"
            )
            assert str(item.skill_read_id) == review["skill"]["read_id"]
            assert (
                await history(
                    svc.repo, OWNER, UsageFilters.model_validate(dict(status="used"))
                )
            ).matched == 1
        assert "warehouse" not in item.model_dump_json()


@pytest.mark.parametrize(
    "when", ["decline", "before", "after", "expired", "replaced", "different_price"]
)
async def test_turn_program_rechecks_before_dispatch(db, when):
    from program_control_fixture import withdraw
    from test_capabilities_db import OTHER

    from app.domain.workbench.errors import NotFound, WorkbenchError

    sid, factory, executor, call, token = await program(db, "work")
    cid = call["id"]
    source = call["detail"]["source"]

    async with db() as s:
        svc = factory(s, browser=True)
        with pytest.raises(NotFound):
            await svc.actions.decide(OTHER, cid, approval(call))
        (visible,) = await svc.actions.calls(OWNER, sid)
        assert "accept" in visible["business_decision"]["options"]
        assert visible["detail"]["review"]["arguments"] == {"to": "warehouse"}
        assert (
            visible["detail"]["review"]["approval_token"]
            == call["detail"]["approval_token"]
        )
        Call.model_validate(visible)
        if when == "decline":
            assert (await svc.actions.decide(OWNER, cid, approval(call, "decline")))[
                "status"
            ] == "declined"
        elif when != "before":
            await svc.actions.decide(OWNER, cid, approval(call))
        if when in ("before", "after"):
            await withdraw(svc.repo, OWNER, source["source_id"], 1, source["digest"])
        if when == "before":
            (stale,) = await svc.actions.calls(OWNER, sid, cid)
            assert stale["business_decision"]["options"] == ["decline"]
            assert stale["status"] == "awaiting_approval"
            Call.model_validate(stale)
            with pytest.raises(WorkbenchError):
                await svc.actions.decide(OWNER, cid, approval(call))
            assert (await svc.actions.decide(OWNER, cid, approval(call, "decline")))[
                "status"
            ] == "declined"
    async with db() as s:
        svc = factory(s)
        repo = svc.repo
        if when in ("decline", "before"):
            assert not await s.scalar(text("SELECT count(*) FROM workbench_tasks"))
        else:
            task = str(
                await s.scalar(
                    text("SELECT id FROM workbench_tasks WHERE idempotency_key=:cid"),
                    dict(cid=cid),
                )
            )
            if when == "expired":
                async with repo.transaction():
                    await repo.capability_runtime_event(
                        sid, "", call["detail"]["invocation"]["turn_id"], started=False
                    )
            if when == "replaced":
                selected = await svc.choices.selection(OWNER, sid)
                await svc.choices.save_selection(
                    OWNER, sid, SelectionPut(revision=selected["revision"], programs=())
                )
            if when == "different_price":
                svc.operations.script_tariff = TARIFF.model_copy(
                    update={"revision": TARIFF.revision + 1}
                )
            await drive_script(svc, task)
            assert (await repo.get_task(task))["state"] == "REJECTED"
            assert (await repo.capability_call(OWNER, cid))[
                "status"
            ] == "not_dispatched"
        assert not await repo.script_budget_entries(cid)
        assert not executor.calls


@pytest.mark.parametrize("interrupt", ["stop", "withdraw"])
async def test_program_does_not_send_input_after_preparation(
    db, monkeypatch, interrupt
):
    from program_control_fixture import withdraw
    from test_capabilities_db import OTHER

    from app.domain.workbench.errors import NotFound

    sid, factory, executor, call, _ = await program(db, "chat")
    cid = call["id"]
    prepared, stopped = [], []

    async def stop(owner, run):
        stopped.append((owner, run))

    async def prepare(owner, run, body):
        prepared.append((owner, run))
        async with db() as s:
            web = factory(s, browser=True)
            if interrupt == "withdraw":
                src = call["detail"]["source"]
                await withdraw(web.repo, OWNER, src["source_id"], 1, src["digest"])
                return
            with pytest.raises(NotFound):
                await web.delivery.stop_action(OTHER, cid)
            for _ in range(2):
                result = await web.delivery.stop_action(OWNER, cid)
                assert result["detail"]["result"]["stop_requested"]

    monkeypatch.setattr(executor, "prepare", prepare)
    monkeypatch.setattr(executor, "request_stop", stop)
    async with db() as s:
        svc = factory(s)
        await svc.actions.decide(OWNER, cid, approval(call))
        task = str(
            (
                await s.execute(
                    text("SELECT id FROM workbench_tasks WHERE idempotency_key=:cid"),
                    dict(cid=cid),
                )
            ).scalar_one()
        )
        await drive_script(svc, task)
        await svc.delivery.dispatch_approved(OWNER, cid)
        await drive_script(svc, task)
        (receipt,) = await svc.actions.calls(OWNER, sid)
        assert receipt["id"] == cid and receipt["status"] == "dispatching"
        assert receipt["detail"]["result"]["stop_requested"]
        assert prepared == stopped == [(OWNER, cid)]
        assert not executor.calls
        assert set(await svc.repo.script_budget_entries(cid)) == {"reserve"}
        assert (await svc.repo.get_session(sid))["wheel"] == "user"


async def test_skill_program_revoked_before_approval(db):
    from skill_import_fixture import decide_example

    from app.application.workbench import skill_changes
    from app.domain.workbench.errors import WorkbenchError

    sid, factory, executor, call, _ = await program(db, "chat", with_skill=True)
    skill = call["detail"]["program_turn"]["skill"]["skill_id"]
    async with db() as s:
        svc = factory(s)
        impact, _, _ = await skill_changes.preview(svc, OWNER, skill, "disable")
        assert [str(r.call_id) for r in impact.uses] == [call["id"]]
        await decide_example(svc, OWNER, skill, "disable")
        with pytest.raises(WorkbenchError):
            await svc.actions.decide(OWNER, call["id"], approval(call))
        assert not executor.calls
