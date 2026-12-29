"""Opening a billing receipt only reads the original event, never starts another turn."""

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_draft_trials_db import DRAFTS, example, fields, sample, save
from test_formal_method_use_routes_db import application
from test_program_trials_db import PATH, review
from test_registry_source_tasks_db import setup
from test_usage_reporting_db import Receiver, record
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db
from test_workbench_routes import make_client as make_client
from turn_model_fixture import platform_turn

from app.application.workbench.session_service import SessionService
from app.application.workbench.source_tasks import drive_script
from app.application.workbench.usage_reporting import deliver
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.usage_outbox import UsageQueue


async def test_original_then_missing_ambiguous_and_foreign(db, make_client):
    _, _, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        await platform_turn(SessionService(repo), sid, OWNER, "private", "req")
        async with repo.transaction():
            await repo.acquire_leases(runner_id="worker", ttl_seconds=60)
            [cmd] = await repo.claim_commands(claimed_by="worker")
            await repo.require_dispatch(cmd, begin=True)
            data = dict(
                command_id=cmd["id"],
                request_id="req",
                by="user",
                thread_id="private-thread",
                turn=dict(id="private-turn"),
                agent_dispatch=cmd["payload"]["agent_dispatch"],
            )
            opened = await repo.append_event(
                session_id=sid, kind="turn", event_type="turn/accepted", payload=data
            )
    ref, connection, _ = await record(db, sid)
    path = f"/api/workbench/usage/{ref}"
    session_path = f"/api/workbench/sessions/{sid}/usage"
    queue, client = UsageQueue(db), Receiver()
    assert await deliver(queue, client)
    async with make_client(OWNER) as http:
        assert (await http.get(path)).status_code == 404
        initial = await http.get(session_path)
        assert "no-store" in initial.headers["cache-control"]
        assert (
            initial.json()["pending_receipts"] == 1 and initial.json()["receipts"] == []
        )
    async with db() as s, s.begin():
        await s.execute(text("update workbench_usage_outbox set next_check=now()"))
    assert await deliver(queue, client)
    async with make_client(OTHER) as http:
        assert (await http.get(path)).status_code == 404
    async with make_client(OWNER) as http:
        r = await http.get(path)
        assert r.status_code == 200 and "no-store" in r.headers["cache-control"]
        view = r.json()
        assert view["session_id"] == str(sid)
        assert view["receipt"]["reference"] == str(ref)
        assert view["execution"]["source_id"] == opened["id"]
        assert view["execution"]["receipts"] == [view["receipt"]]
        matched = (await http.get(session_path)).json()
        assert matched["pending_receipts"] == 0 and matched["receipts"] == [
            view["receipt"]
        ]
        assert "private-" not in r.text and str(connection) not in r.text
        assert (await http.get(path)).json() == view
        assert (await http.post(path)).status_code in (403, 405)
    async with db() as s, s.begin():
        await s.execute(
            text("update workbench_sessions set archived_at=now() where id=:sid"),
            dict(sid=sid),
        )
    async with make_client(OWNER) as http:
        assert (await http.get(path)).json()["archived"] is True
    async with db() as s, s.begin():
        assert await s.scalar(text("select count(*) from workbench_commands")) == 1
        await WorkbenchRepository(s).append_event(
            session_id=sid, kind="turn", event_type="turn/accepted", payload=data
        )
    async with make_client(OWNER) as http:
        assert (await http.get(path)).json()["execution"] is None
    async with db() as s, s.begin():
        await s.execute(text("update workbench_usage_outbox set ack=ack-'evidence'"))
    async with make_client(OWNER) as http:
        assert (await http.get(path)).status_code == 404


@pytest.mark.parametrize("draft", [False, True])
async def test_original_program_receipt_cannot_open_private_session(
    db, make_client, draft
):
    _, req, service, executor = await setup(db, "script")
    async with AsyncClient(
        transport=ASGITransport(application(db, service)), base_url="http://testserver"
    ) as author:
        if draft:
            path = DRAFTS + str(req.source_id)
            row = await save(author, path, fields(example()))
            _, body = await sample(author, path, row)
        else:
            body = await review(
                author,
                dict(req.model_dump(mode="json"), expected={"receipt": "office"}),
            )
        accepted = (await author.post(PATH, json=body)).json()
        tid = accepted["task_id"]
        async with db() as s:
            svc = service(WorkbenchRepository(s))
            await drive_script(svc, tid)
            await svc.delivery.reconcile_scripts()
            await drive_script(svc, tid)
    [ref] = executor.calls
    path = f"/api/workbench/usage/{ref}"
    async with make_client(OWNER) as http:
        assert (await http.get(path)).status_code == 404
    async with db() as s, s.begin():
        await s.execute(
            text("""INSERT INTO auth_user(id,issuer,subject,roles,scopes,surface)
                    VALUES (:owner,'https://issuer.test','owner','[]','[]','web')"""),
            dict(owner=OWNER),
        )
    assert await deliver(UsageQueue(db), Receiver())
    async with make_client(OTHER) as http:
        assert (await http.get(path)).status_code == 404
    async with make_client(OWNER) as http:
        response = await http.get(path)
        assert response.status_code == 200, response.text
        assert "no-store" in response.headers["cache-control"]
        view = response.json()
        assert view == dict(
            kind="program-trial",
            receipt=view["receipt"],
            trial_id=accepted["trial_id"],
            target=accepted["source"],
        )
        assert view["receipt"]["reference"] == str(ref)
        assert view["receipt"]["kind"] == "script"
        assert (await http.get(path)).json() == view
        async with db() as s, s.begin():
            sid = await s.scalar(
                text("SELECT session_id FROM workbench_tasks WHERE id=:tid"),
                dict(tid=tid),
            )
            assert sid
            await s.execute(
                text(
                    'UPDATE workbench_usage_outbox SET fact=fact||\'{"role":"unrelated"}\'::jsonb WHERE ref=:ref'
                ),
                dict(ref=ref),
            )
        assert (
            await http.get(f"/api/workbench/sessions/{sid}/usage")
        ).status_code == 404
        assert (await http.get(path)).status_code == 404
    assert executor.calls == [ref]
