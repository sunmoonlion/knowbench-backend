"""A session can pin an exact personal program without approving a call."""

import asyncio
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from program_control_fixture import withdraw
from sqlalchemy import text
from test_capabilities_db import OTHER, OWNER, service
from test_capability_routes_db import application, principal
from test_program_recommendations_db import register
from test_resource_catalog_db import ROOT
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed

from app.domain.workbench.capabilities import SelectionPut
from app.domain.workbench.resource_catalog import ResourceQuery
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware.auth import get_web_current_user

DEFAULTS = ROOT + "/program-defaults"
CHOICES = ROOT + "/program-choices"


async def test_turn_choice_consumed_once_at_ack_and_never_by_late_event(db):
    from test_formal_script_execution_db import TARIFF, Executor

    from app.application.workbench.conversation_programs import search

    for _ in range(2):
        await register(db, uuid4(), 1)
    _, _, sid = await seed(db, kind="work")
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        svc.script_executor = Executor()
        svc.operations.script_tariff = TARIFF
        a, b = (await search(repo, OWNER, ResourceQuery(), None)).items
        choices = [
            dict(item.pin.model_dump(mode="json"), scope=scope)
            for item, scope in [(a, "turn"), (b, "session")]
        ]
        view = await svc.choices.selection(OWNER, sid)

        def selection(revision):
            return SelectionPut.model_validate(
                dict(revision=revision, programs=choices)
            )

        saved = await svc.choices.save_selection(
            OWNER, sid, selection(view["revision"])
        )

        async def event(scope, turn, started=True):
            async with repo.transaction():
                await repo.capability_runtime_event(
                    sid, scope["scope_id"], turn, started=started
                )
            record = await repo.capability_runtime_by_session(sid)
            assert record
            return record

        offline = service(repo)
        offline.runtime_url = ""
        unavailable = await offline.turns.prepare(OWNER, sid)
        skipped = await event(unavailable, "offline")
        assert not skipped["runtime"]["programs"]
        assert skipped["detail"]["programs"] == choices
        await event(unavailable, "offline", False)
        first = await svc.turns.prepare(OWNER, sid)
        prepared = await svc.turns.prepare(OWNER, sid)
        stale = await event(first, "old")
        assert stale["detail"]["programs"] == choices
        active = await event(prepared, "second")
        assert active["runtime"]["programs"] == choices
        assert active["detail"]["programs"] == choices[1:]
        assert (
            active["revision"]
            == saved["revision"] + 1
            == active["runtime"]["selection_revision"]
        )

        async def scopes(item):
            return [
                r.program_scope for r in await repo.program_references(OWNER, item.pin)
            ]

        assert await scopes(a) == ["turn"]
        assert await scopes(b) == ["session"]
        assert (await event(prepared, "second"))["revision"] == active["revision"]
        await event(prepared, "second", False)
        assert await scopes(a) == []
        assert await scopes(b) == ["session"]
        next_turn = await svc.turns.prepare(OWNER, sid)
        assert (await event(next_turn, "third"))["runtime"]["programs"] == choices[1:]
        await event(next_turn, "third", False)
        saved = await svc.choices.save_selection(
            OWNER, sid, selection(active["revision"])
        )
        pending = await svc.turns.prepare(OWNER, sid)
        revised = await svc.choices.save_selection(
            OWNER, sid, selection(saved["revision"])
        )
        late = await event(pending, "late")
        assert late["revision"] == revised["revision"]
        assert late["detail"]["programs"] == choices
        assert late["runtime"]["selection_revision"] != late["revision"]


async def test_chat_work_choices_and_recovery(db):
    source = uuid4()
    for version in (1, 2):
        await register(db, source, version)
    env, sandbox, old = await seed(db, kind="chat")
    app = application(db, None)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:

        async def read(url):
            res = await http.get(url)
            assert res.status_code == 200, res.text
            return res.json()

        async def choices(term=""):
            result = await http.post(CHOICES, json={"term": term})
            assert result.status_code == 200, result.text
            return result.json()

        def endpoint(sid):
            return f"/api/workbench/sessions/{sid}/capabilities"

        assert (await read(DEFAULTS)) == {"revision": 0, "chat": [], "work": []}
        assert (await choices("not-found")) == {"items": [], "more": False}
        result = await choices("履约")
        assert result == await choices("TYPED")
        assert "content" not in str(result) and "input_schema" not in str(result)
        latest, first = result["items"]
        one, two = first["pin"], latest["pin"]
        assert one["version"] == 1 and two["version"] == 2
        assert (await read(endpoint(old)))["programs"] == []
        command = dict(operation_id=str(uuid4()), revision=0, chat=[one], work=[two])
        assert (
            await http.put(DEFAULTS, json=command | {"work": [one, two]})
        ).status_code == 422
        assert (
            await http.put(
                DEFAULTS, json=command | {"work": [two | {"control_revision": 5}]}
            )
        ).status_code == 409
        first_write, repeat = await asyncio.gather(
            *(http.put(DEFAULTS, json=command) for _ in range(2))
        )
        assert first_write.status_code == 200, first_write.text
        receipt = DEFAULTS + "/" + str(command["operation_id"])
        assert first_write.json() == repeat.json() == await read(receipt)
        assert (
            await http.put(DEFAULTS, json=command | {"chat": []})
        ).status_code == 409
        assert (
            await http.put(DEFAULTS, json=command | {"operation_id": str(uuid4())})
        ).status_code == 409
        assert (await read(DEFAULTS)) == dict(revision=1, chat=[first], work=[latest])
        assert (await read(endpoint(old)))["programs"] == []
        _, _, chat = await seed(db, kind="chat", root="/home/u/research/next")
        _, _, work = await seed(db, kind="work", root="/home/u/research/later")
        for sid, choice in ((chat, first), (work, latest)):
            assert (await read(endpoint(sid)))["programs"] == [
                choice | {"scope": "session"}
            ]

        async with db() as session, session.begin():
            repo = WorkbenchRepository(session)
            hidden = await repo.create_session(
                owner_actor_id=OWNER,
                sandbox_id=sandbox,
                project_id=None,
                environment_id=None,
                project_root=None,
                agent_target="knowbench.default",
                origin="service-answer",
                kind="chat",
            )
            assert not (await repo.capability_selection(OWNER, hidden))["detail"].get(
                "programs"
            )

        url = endpoint(chat)
        current = await read(url)
        edit = dict(revision=current["revision"], programs=[two | {"scope": "turn"}])
        for invalid in ({"scope": "always"}, {"approved": True}):
            assert (
                await http.put(
                    url, json=edit | {"programs": [edit["programs"][0] | invalid]}
                )
            ).status_code == 422
        updated = await http.put(url, json=edit)
        assert updated.status_code == 200, updated.text
        assert updated.json()["programs"] == [latest | {"scope": "turn"}]
        assert (await http.put(url, json=edit)).status_code == 409
        assert (
            await http.put(url, json={"revision": updated.json()["revision"]})
        ).status_code == 409
        assert (await read(DEFAULTS))["chat"] == [first]

        refs = await read(
            f"{ROOT}/sources/{source}/2/references?digest={two['digest']}"
        )
        assert refs["presets"] == ["work"]
        assert {(r["id"], r["program_scope"]) for r in refs["items"]} == {
            (str(work), "session"),
            (str(chat), "turn"),
        }
        async with db() as session:
            decision = await withdraw(
                WorkbenchRepository(session), OWNER, source, 2, two["digest"]
            )
            assert decision.impact and decision.impact.uses
            assert decision.impact.uses.presets == ("work",)
            assert decision.impact.uses.sessions == 2
        assert (await read(DEFAULTS))["work"][0]["status"] == "withdrawn"
        assert (await read(url))["programs"][0]["status"] == "withdrawn"
        assert (await http.put(DEFAULTS, json=command)).json() == first_write.json()
        assert (
            await http.put(url, json=edit | {"revision": updated.json()["revision"]})
        ).status_code == 409
        _, _, later = await seed(db, kind="work", root="/home/u/research/other")
        changed = await read(endpoint(later))
        assert not changed["programs"]
        assert {"ref": str(source), "code": "default_program_changed"} in changed[
            "issues"
        ]
        clear = dict(operation_id=str(uuid4()), revision=1, chat=[], work=[])
        assert (await http.put(DEFAULTS, json=clear)).status_code == 200
        assert (await read(DEFAULTS)) == dict(revision=2, chat=[], work=[])
        assert (await read(endpoint(work)))["programs"][0]["pin"] == two
        assert (
            await http.put(
                url, json=dict(revision=updated.json()["revision"], programs=[])
            )
        ).status_code == 200
        async with db() as session, session.begin():
            await session.execute(
                text("UPDATE workbench_sessions SET archived_at=now() WHERE id=:sid"),
                {"sid": work},
            )
        archived = await read(endpoint(work))
        assert not archived["editable"] and not archived["programs"]
        assert (
            await http.put(
                endpoint(work), json=dict(revision=archived["revision"], programs=[])
            )
        ).status_code == 409
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert not (await choices())["items"]
        assert (await http.get(receipt)).status_code == 404
        assert (await http.put(DEFAULTS, json=command)).status_code == 404
        assert (await http.get(url)).status_code == 404
    async with db() as session:
        assert (
            await session.execute(text("SELECT count(*) FROM workbench_calls"))
        ).scalar_one() == 0
        assert (
            await session.execute(
                text("SELECT count(*) FROM workbench_program_defaults")
            )
        ).scalar_one() == 2
