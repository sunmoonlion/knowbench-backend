"""The second definition is a test fixture. Production registers only the default."""

from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from test_workbench_ledger_db import OWNER, ROOT, handover, seed
from test_workbench_ledger_db import db as db
from test_workbench_runner_db import FakeAppServer, _started
from test_workbench_task_runtime_db import close

from app.application.workbench import collaboration_runtime as upper
from app.application.workbench.default_agent import DefaultAgent
from app.application.workbench.ledger import Ledger
from app.application.workbench.session_service import SessionService
from app.domain.workbench.errors import StaleStateVersion
from app.infrastructure.workbench.repository import WorkbenchRepository

DEFAULT = "knowbench.default"
DELEGATE = "test.delegate"


async def test_same_sandbox_routes_turns_to_their_own_session_and_agent(
    db, monkeypatch
):
    calls = []

    class Delegate(DefaultAgent):
        async def start_turn(self, client, thread_id, *args):
            calls.append((thread_id, self.assignment))
            return await super().start_turn(client, thread_id, *args)

    standard = upper.runtime
    assert standard.targets == (DEFAULT,)
    both = upper.CollaborationRuntime(
        standard.default, delegates=(upper.AgentDefinition(DELEGATE, "2", Delegate),)
    )
    fake = FakeAppServer()
    await fake.start()
    runner, sb, first, thread = await _started(db, fake)
    try:
        monkeypatch.setattr(upper, "runtime", both)
        async with db() as s:
            service = SessionService(WorkbenchRepository(s))
            second = (
                await service.start(
                    owner_actor_id=OWNER, kind="chat", agent_target=DELEGATE
                )
            )["session_id"]
            await service.accept_user_turn(second, OWNER, "second", "turn-second")
            await service.accept_user_turn(first, OWNER, "first", "turn-first")
        monkeypatch.setattr(upper, "runtime", standard)
        assert await runner.run_once() == 1
        link = runner.links[sb]
        assert not calls and link.session_targets == {first: DEFAULT}
        async with db() as s:
            rows = await s.execute(
                text(
                    "SELECT agent_target,status FROM workbench_commands WHERE kind='turn.start'"
                )
            )
            assert dict(rows.all()) == {DEFAULT: "done", DELEGATE: "pending"}

        monkeypatch.setattr(upper, "runtime", both)
        assert await runner.run_once() == 1
        assert runner.links[sb] is link and len(fake.auth_headers) == 1
        assert link.session_targets == {first: DEFAULT, second: DELEGATE}
        [(other_thread, assignment)] = calls
        assert (
            assignment.definition_id == DELEGATE
            and assignment.definition_version == "2"
        )
        assert thread != other_thread
        assert link.threads[thread] == first and link.threads[other_thread] == second
        async with db() as s:
            repo = WorkbenchRepository(s)
            for sid, target in [(first, DEFAULT), (second, DELEGATE)]:
                [receipt] = await repo.list_record_events(
                    session_id=sid, types=("turn/accepted",)
                )
                assert receipt["payload"]["agent_dispatch"]["definition_id"] == target
        link.pending_threads["foreign-question"] = (other_thread, None)
        with pytest.raises(RuntimeError, match="another session"):
            await runner.handle(
                {
                    "session_id": first,
                    "sandbox_id": sb,
                    "agent_target": DEFAULT,
                    "kind": "approval.respond",
                    "payload": {"request_id": "foreign-question"},
                }
            )
    finally:
        await close(runner)
        await fake.close()


async def test_recovery_and_claim_follow_the_delegated_task(db, monkeypatch):
    _, sb, first = await seed(db)
    standard = upper.runtime
    delegate = upper.AgentDefinition(DELEGATE, "1", DefaultAgent)
    monkeypatch.setattr(
        upper,
        "runtime",
        upper.CollaborationRuntime(standard.default, delegates=(delegate,)),
    )
    async with db() as s:
        repo = WorkbenchRepository(s)
        project = (await repo.get_session(first))["project_id"]
        second = (
            await SessionService(repo).start(
                owner_actor_id=OWNER,
                kind="expert",
                project_id=str(project),
                agent_target=DELEGATE,
            )
        )["session_id"]
        task_id = (await Ledger(repo).handover(handover(second), owner_actor_id=OWNER))[
            "task_id"
        ]
        assignment, _ = await upper.assignment_for(repo, task_id)
        assert assignment.definition_id == DELEGATE
        async with repo.transaction():
            await repo.enqueue_command(
                session_id=second,
                sandbox_id=sb,
                kind="task.drive",
                payload={"task_id": task_id},
            )
            monkeypatch.setattr(upper, "runtime", standard)
            assert not await repo.acquire_leases(runner_id="default", ttl_seconds=30)
            assert not await repo.unsettled_tasks([sb])
            monkeypatch.setattr(
                upper,
                "runtime",
                upper.CollaborationRuntime(None, delegates=(delegate,)),
            )
            assert await repo.acquire_leases(runner_id="delegate", ttl_seconds=30) == [
                sb
            ]
            [task] = await repo.unsettled_tasks([sb])
            assert task["id"] == task_id and task["drive_queued"]
            [cmd] = await repo.claim_commands(claimed_by="delegate")
            assert cmd["agent_target"] == DELEGATE and cmd["session_id"] == second
            delegated = upper.runtime
            monkeypatch.setattr(upper, "runtime", standard)
            assert await repo.requeue_stale_commands(older_than_seconds=-1) == 0
            monkeypatch.setattr(upper, "runtime", delegated)
            assert await repo.requeue_stale_commands(older_than_seconds=-1) == 1
            [retry] = await repo.claim_commands(claimed_by="delegate")
            assert retry["agent_target"] == DELEGATE and retry["id"] == cmd["id"]


async def test_missing_or_wrong_command_target_never_reaches_codex(db):
    fake = FakeAppServer()
    await fake.start()
    runner, sb, sid, _ = await _started(db, fake)
    try:
        cmd = {
            "session_id": sid,
            "sandbox_id": sb,
            "kind": "session.start_thread",
            "payload": {},
        }
        started = len(fake.requests)
        for invalid in [
            cmd,
            {**cmd, "agent_target": DELEGATE},
            {**cmd, "sandbox_id": str(uuid4()), "agent_target": DEFAULT},
        ]:
            with pytest.raises(RuntimeError, match="does not match"):
                await runner.handle(invalid)
        with pytest.raises(StaleStateVersion, match="assignment missing"):
            await runner.handle({**cmd, "kind": "turn.start", "agent_target": DEFAULT})
        async with db() as s:
            repo = WorkbenchRepository(s)
            with pytest.raises(StaleStateVersion):
                async with repo.transaction():
                    await repo.enqueue_command(
                        session_id=sid,
                        sandbox_id=str(uuid4()),
                        kind="session.start_thread",
                        payload={},
                    )
            async with repo.transaction():
                await repo.release_leases(runner_id=runner.runner_id)
            with pytest.raises(RuntimeError, match="sandbox lease"):
                await runner.handle({**cmd, "agent_target": DEFAULT})
            with pytest.raises(IntegrityError):
                async with repo.transaction():
                    await s.execute(
                        text("""INSERT INTO workbench_commands (id,session_id,sandbox_id,kind,payload)
                        VALUES (:id,:sid,:sb,'session.start_thread','{}')"""),
                        {"id": str(uuid4()), "sid": sid, "sb": sb},
                    )
        assert len(fake.requests) == started
    finally:
        await close(runner)
        await fake.close()


async def test_routing_upgrade_binds_existing_sessions_and_requires_explicit_new_targets(
    db,
):
    _, _, sid = await seed(db)
    scripts = ScriptDirectory(str(ROOT / "alembic"))
    revision = scripts.get_revision("20261213_0074").module

    def cycle(connection):
        with Operations.context(MigrationContext.configure(connection)):
            revision.downgrade()
            revision.upgrade()

    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await (await s.connection()).run_sync(cycle)
            session = await repo.get_session(sid)
            assert session["agent_target"] == DEFAULT
            assert await s.scalar(text("SELECT count(*) FROM workbench_commands")) == 0
            assert (
                await s.scalar(
                    text("""SELECT count(*) FROM information_schema.columns
                WHERE table_schema=current_schema() AND table_name IN ('workbench_sessions','workbench_commands')
                AND column_name='agent_target' AND column_default IS NULL""")
                )
                == 2
            )
