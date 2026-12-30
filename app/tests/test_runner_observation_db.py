"""Staff can observe the poll loop without starting work or reading a user's session."""

import asyncio
from dataclasses import replace
from uuid import uuid4

import httpx
from sqlalchemy import text
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed
from test_workbench_runner_db import FakeAppServer, _started

from app.application.workbench import collaboration_runtime as upper
from app.application.workbench.runner_observation import RunnerObservation, snapshot
from app.domain.workbench.engine_observation import EnginePulse, Handshake
from app.domain.workbench.engine_release import CODEX_VERSION, LINK_VERSION
from app.infrastructure.workbench.repository import (
    SqlWorkbenchStores,
    WorkbenchRepository,
)
from app.interfaces.http.admin import diagnostics
from app.main import app


async def read(db):
    async with db() as session:
        return await snapshot(WorkbenchRepository(session))


async def test_poll_loop_connections_and_shutdown(db, monkeypatch):
    committed = asyncio.Event()
    report_original = RunnerObservation._report

    async def observed(self, *args):
        await report_original(self, *args)
        committed.set()

    monkeypatch.setattr(RunnerObservation, "_report", observed)
    before = await read(db)
    assert before.engine.reported == [] and before.engine.last_handshake is None
    assert before.definition == "knowbench.default" and before.version == "1"
    assert (
        before.last_report is None and before.connections is None and not before.polling
    )
    fake = FakeAppServer()
    await fake.start()
    runner, _, sid, _ = await _started(db, fake, "private-runner")
    job = asyncio.create_task(runner.run_forever())
    try:
        await asyncio.wait_for(committed.wait(), 6)
        report = await read(db)
        assert report.engine.expected == CODEX_VERSION
        assert report.engine.expected_link == LINK_VERSION
        assert report.engine.reported == [CODEX_VERSION]
        assert report.engine.last_handshake <= report.checked_at
        assert not report.engine.rejected and not report.engine.unidentified
        assert report.connections == report.live_leases == report.polling == 1
        assert report.last_report and report.last_report <= report.checked_at
        assert not report.claimed and not report.waiting and not report.needs_check
        for private in (sid, "private-runner", runner.runner_id):
            assert private not in report.model_dump_json()
    finally:
        runner.stop()
        await job
        await fake.close()
    ended = await read(db)
    assert (
        ended.last_report is None
        and not ended.live_leases
        and ended.connections is None
    )


async def test_mismatched_stalled_and_missing_definition(db, monkeypatch):
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            for i, (version, ok) in enumerate([("1", True), ("1", False), ("2", True)]):
                key = uuid4()
                await repo.record_runner_poll(
                    key,
                    definition="knowbench.default",
                    version=version,
                    successful=ok,
                    engine=EnginePulse.collect([(True, None)] * 7),
                    valid_seconds=30,
                )
                if not i:
                    await session.execute(
                        text("""UPDATE workbench_runner_observations
                      SET observed_at=now()-interval '1 minute', valid_until=now()-interval '1 second'
                      WHERE instance=:key"""),
                        {"key": key},
                    )
    result = await read(db)
    assert result.stale == result.failing == result.other_versions == 1
    assert result.polling == 0 and result.connections is None
    active = upper.runtime.default
    upgraded = replace(active, version="2", compatible_from=frozenset({"0"}))
    monkeypatch.setattr(
        upper,
        "runtime",
        upper.CollaborationRuntime(
            upgraded,
            retained=(
                active,
                replace(active, definition_id="unrelated", version="secret"),
            ),
        ),
    )
    latest = await read(db)
    assert latest.polling == 1 and latest.connections == 7
    assert latest.compatible_from == ["0"] and latest.retained == ["1"]
    monkeypatch.setattr(upper, "runtime", upper.CollaborationRuntime(None))
    empty = await read(db)
    assert empty.definition is None and not empty.polling and empty.other_versions == 2


async def test_unavailable_never_masks_failures_or_holds_a_lease(
    db, monkeypatch, caplog
):
    observer = RunnerObservation(SqlWorkbenchStores(db), 1)
    original = WorkbenchRepository.record_runner_poll

    async def broken(*args, **kwargs):
        raise RuntimeError("private")

    monkeypatch.setattr(WorkbenchRepository, "record_runner_poll", broken)
    observer.completed(successful=True, engine=EnginePulse.collect([(True, None)]))
    await observer.writer
    assert observer.unavailable and "runner_observation_unavailable" in caplog.messages
    assert (await read(db)).last_report is None
    monkeypatch.setattr(WorkbenchRepository, "record_runner_poll", original)
    observer.next_report = 0
    observer.completed(successful=False, engine=EnginePulse.collect([]))
    await observer.writer
    assert not observer.unavailable
    report = await read(db)
    assert report.failing == 1 and report.connections is None and not report.live_leases
    await observer.close()


async def test_platform_screen_read_only_and_no_queue_inference(db, monkeypatch):
    _, sb, sid = await seed(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await session.execute(
                text("DELETE FROM workbench_commands WHERE session_id=:sid"),
                {"sid": sid},
            )
            for state, status, dispatched in [
                ("ready", "pending", False),
                ("check", "failed", True),
                ("check", "done", False),
                ("sent", "claimed", True),
                ("cancelled", "failed", False),
            ]:
                await session.execute(
                    text("""INSERT INTO workbench_commands
                   (session_id,sandbox_id,kind,agent_target,payload,status,dispatch_state,dispatched_at,created_at)
                   VALUES (:sid,:sb,'turn.start','knowbench.default','{"text":"private question"}',
                   :status,:state,CASE WHEN :sent THEN now() END, now()-interval '2 minutes')"""),
                    dict(sb=sb, sid=sid, status=status, state=state, sent=dispatched),
                )

        async def totals():
            return (
                await session.execute(
                    text("""SELECT
               (SELECT count(*) FROM workbench_sandbox_leases),
               (SELECT count(*) FROM workbench_calls),
               (SELECT count(*) FROM workbench_session_events),
               (SELECT jsonb_agg(c ORDER BY c.id) FROM workbench_commands c)
            """)
                )
            ).one()

        before = await totals()
        monkeypatch.setitem(
            app.dependency_overrides, diagnostics.get_db_session, lambda: session
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            path = "/api/admin/v1/diagnostics/tasks/platform-agent"
            assert (await client.get(path)).status_code in (401, 403)
            monkeypatch.setitem(
                app.dependency_overrides,
                diagnostics.require_knowbench_admin,
                lambda: "runtime",
            )
            for _ in range(2):
                shown = await client.get(path)
                assert (
                    shown.status_code == 200
                    and "no-store" in shown.headers["Cache-Control"]
                )
                for secret in (sid, sb, "private question"):
                    assert secret not in shown.text
                data = shown.json()
                assert data["waiting"] == data["claimed"] == data["needs_check"] == 1
                assert data["claim_batch"] == 20 and data["oldest_seconds"] >= 120
                assert data["connections"] is None and data["last_report"] is None
            assert await totals() == before

            async def unavailable(*args):
                raise RuntimeError("private service failure")

            monkeypatch.setattr(WorkbenchRepository, "platform_activity", unavailable)
            failure = await client.get(path)
            assert failure.status_code == 503 and "private service" not in failure.text
            assert "no-store" in failure.headers["Cache-Control"]


async def test_mix_of_old_unidentified_and_disconnected_hosts_is_not_qualified(db):
    pulse = EnginePulse.collect(
        [
            (False, Handshake.read({"userAgent": "private/0.155.1 (Linux; private)"})),
            (False, Handshake.read({"userAgent": "private/secret"})),
            (False, Handshake.read({"userAgent": "private/" + CODEX_VERSION})),
        ]
    )
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await repo.record_runner_poll(
                uuid4(),
                definition="knowbench.default",
                version="1",
                successful=True,
                engine=pulse,
                valid_seconds=30,
            )
            await session.execute(
                text("UPDATE workbench_runner_observations SET engine_revision='prior'")
            )
            await session.execute(
                text("""INSERT INTO workbench_runner_observations
              (instance,definition,version,observed_at,valid_until,successful,connections)
              VALUES (:key,'knowbench.default','1',now(),now()+interval '1 minute',true,1)"""),
                {"key": uuid4()},
            )
    result = await read(db)
    assert result.engine.reported == ["0.155.1"]
    assert result.engine.different_release == result.engine.missing_release == 1
    assert result.engine.rejected == result.engine.unidentified == 1
    assert result.connections == 1
    assert (
        "private" not in result.model_dump_json()
        and "secret" not in result.model_dump_json()
    )
    async with db() as session:
        async with session.begin():
            await session.execute(
                text(
                    """UPDATE workbench_runner_observations SET observed_at=now()-interval '2 minutes',valid_until=now()-interval '1 minute'"""
                )
            )
    expired = await read(db)
    assert (
        expired.engine.reported == []
        and not expired.engine.rejected
        and not expired.engine.last_handshake
    )
