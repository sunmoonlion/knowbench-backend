"""Opening a billing receipt only reads the original event, never starts another turn."""

from sqlalchemy import text
from test_usage_reporting_db import Receiver, record
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db
from test_workbench_routes import make_client as make_client
from turn_model_fixture import platform_turn

from app.application.workbench.session_service import SessionService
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
