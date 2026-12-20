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
from test_workbench_ledger_db import empty_db as empty_db
from test_workbench_runner_db import FakeAppServer, _started
from test_workbench_task_runtime_db import close
from turn_model_fixture import platform_turn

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
            await platform_turn(service, second, OWNER, "second", "turn-second")
            await platform_turn(service, first, OWNER, "first", "turn-first")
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
        link.pending_threads["foreign-question"] = (other_thread, "foreign-turn")
        link.pending_bindings["foreign-question"] = "foreign-binding"
        link.active_turns[other_thread] = "foreign-turn"
        with pytest.raises(RuntimeError, match="another session"):
            await runner.handle(
                {
                    "session_id": first,
                    "sandbox_id": sb,
                    "agent_target": DEFAULT,
                    "kind": "approval.respond",
                    "lease_generation": link.generation,
                    "payload": {
                        "request_id": "foreign-question",
                        "interaction_id": str(uuid4()),
                        "native_binding": "foreign-binding",
                    },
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
        assert assignment is not None and assignment.definition_id == DELEGATE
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
            assert await repo.requeue_stale_commands() == 0
            await repo.release_leases(runner_id="delegate")
            delegated = upper.runtime
            monkeypatch.setattr(upper, "runtime", standard)
            assert await repo.requeue_stale_commands() == 0
            monkeypatch.setattr(upper, "runtime", delegated)
            assert await repo.requeue_stale_commands() == 1
            await repo.acquire_leases(runner_id="delegate", ttl_seconds=30)
            [retry] = await repo.claim_commands(claimed_by="delegate")
            assert retry["lease_generation"] != cmd["lease_generation"]
            with pytest.raises(StaleStateVersion):
                await repo.require_dispatch(cmd, begin=True)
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
    native = scripts.get_revision("20261216_0092").module
    retire = scripts.get_revision("20261216_0095").module
    meter = scripts.get_revision("20261218_0111").module

    def cycle(connection):
        with Operations.context(MigrationContext.configure(connection)):
            # Both the metering view and native grants refer to the agent target.
            meter.downgrade()
            retire.downgrade()
            native.downgrade()
            revision.downgrade()
            revision.upgrade()
            native.upgrade()
            retire.upgrade()
            meter.upgrade()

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


@pytest.mark.parametrize("ack", [False, True])
async def test_lost_dispatch_uses_only_original_receipt_and_never_requeues(db, ack):
    _, _, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = SessionService(repo)
        _, receipt = await platform_turn(svc, sid, OWNER, "one", "lost")
        async with repo.transaction():
            await repo.acquire_leases(runner_id="worker", ttl_seconds=30)
            [cmd] = await repo.claim_commands(claimed_by="worker")
            await repo.require_dispatch(cmd, begin=True)
            if ack:
                await repo.append_event(
                    session_id=sid,
                    kind="turn",
                    event_type="turn/accepted",
                    payload={
                        "command_id": cmd["id"],
                        "request_id": "lost",
                        "turn": {"id": "only"},
                    },
                )
            await repo.release_leases(runner_id="worker")
        async with repo.transaction():
            assert not await repo.finish_command(
                cmd["id"],
                claimed_at=cmd["claimed_at"],
                claimed_by="worker",
                lease_generation=cmd["lease_generation"],
            )
            assert await repo.requeue_stale_commands() == 0
            assert not await repo.claim_commands(claimed_by="worker")
            assert not await repo.acquire_leases(
                runner_id="replacement", ttl_seconds=30
            )
        progress = await svc.lookup_turn(OWNER, "lost")
        assert progress["status"] == ("started" if ack else "verification_required")
        assert progress["command_id"] == receipt["command_id"]
        assert (await platform_turn(svc, sid, OWNER, "one", "lost"))[1]["_replay"]
        if not ack:
            with pytest.raises(StaleStateVersion, match="original command"):
                await platform_turn(svc, sid, OWNER, "two", "different")
            assert (await repo.work_change_state(sid, lock=False))["busy"]
        assert (await s.scalar(text("select count(*) from workbench_commands"))) == 1
        assert await s.scalar(
            text("select dispatch_state from workbench_commands")
        ) == ("confirmed" if ack else "check")
        assert await s.scalar(
            text(
                "select count(*) from workbench_session_events where event_type='command/verification_required'"
            )
        ) == int(not ack)


async def test_unacknowledged_drive_is_not_recreated_by_reconciliation(db):
    _, sb, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        task = (await Ledger(repo).handover(handover(sid), owner_actor_id=OWNER))[
            "task_id"
        ]
        async with repo.transaction():
            await repo.enqueue_command(
                session_id=sid,
                sandbox_id=sb,
                kind="task.drive",
                payload={"task_id": task},
            )
            await repo.acquire_leases(runner_id="lost", ttl_seconds=30)
            [cmd] = await repo.claim_commands(claimed_by="lost")
            await repo.require_dispatch(cmd, begin=True)
            await repo.release_leases(runner_id="lost")
            assert await repo.requeue_stale_commands() == 0
            assert await repo.acquire_leases(runner_id="new", ttl_seconds=30) == [sb]
            [held] = await repo.unsettled_tasks([sb])
            assert held["id"] == task and held["drive_queued"]
            assert not await repo.claim_commands(claimed_by="new")


async def test_migration_never_assumes_pending_means_not_sent(empty_db):
    # Roll back an empty installation. Published MCP receipts must block rollback.
    sb, sid = str(uuid4()), str(uuid4())
    # The claim log depends on dispatch_state. Exercise the actual migration
    # sequence on each side of the legacy insert, including its guards.
    scripts = ScriptDirectory(str(ROOT / "alembic"))
    chain = list(scripts.iterate_revisions("head", "20261215_0082"))
    assert chain[-1].revision == "20261215_0083"

    def migrate(conn, direction):
        with Operations.context(MigrationContext.configure(conn)):
            for rev in chain if direction == "downgrade" else reversed(chain):
                getattr(rev.module, direction)()

    async with empty_db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            conn = await s.connection()
            await conn.run_sync(migrate, "downgrade")
            # Create the legacy rows on 0082. Today's session setup also persists
            # exact Skill snapshots, which must prevent a destructive rollback.
            keys = dict(sb=sb, sid=sid, env=str(uuid4()), owner=OWNER)
            for statement in (
                "INSERT INTO workbench_environments(id,owner_actor_id,name) VALUES(:env,:owner,'fixture')",
                "INSERT INTO workbench_sandboxes(id,owner_actor_id,app_server_url,token_ref) "
                "VALUES(:sb,:owner,'ws://localhost','fixture')",
                "INSERT INTO workbench_sessions(id,owner_actor_id,environment_id,sandbox_id,project_root,kind,agent_target) "
                "VALUES(:sid,:owner,:env,:sb,'/fixture','chat','knowbench.default')",
            ):
                await s.execute(text(statement), keys)
            await s.execute(
                text("""insert into workbench_commands(id,session_id,sandbox_id,kind,payload,agent_target)
                values(:id,:s,:sb,'turn.interrupt','{}','knowbench.default')"""),
                {"id": str(uuid4()), "s": sid, "sb": sb},
            )
            await conn.run_sync(migrate, "upgrade")
            assert not await s.scalar(
                text("SELECT count(*) FROM workbench_turn_claims")
            )
            assert not await repo.acquire_leases(runner_id="new", ttl_seconds=30)
            assert not await repo.claim_commands(claimed_by="new")
            assert (
                await s.scalar(text("select dispatch_state from workbench_commands"))
                == "check"
            )


async def test_private_identity_cannot_ride_a_default_command(db):
    _, sb, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        _, receipt = await platform_turn(
            SessionService(repo), sid, OWNER, "one", "bound"
        )
        async with repo.transaction():
            # A legacy/out-of-band payload claims both an individual identity and
            # the supported default target. Do not lend it the default's route.
            await s.execute(
                text("""UPDATE workbench_commands
                    SET payload=jsonb_set(payload,'{agent_dispatch,agent_id}',to_jsonb('private'::text))
                    WHERE id=:cid"""),
                {"cid": receipt["command_id"]},
            )
            await repo.acquire_leases(runner_id="worker", ttl_seconds=30)
            assert not await repo.claim_commands(claimed_by="worker")
            record = await repo.accepted_request(OWNER, "bound")
            assert record and not record["ack_count"]
            assert record["dispatch_state"] == "check"
        with pytest.raises(upper.AgentUnavailable):
            async with repo.transaction():
                await repo.enqueue_command(
                    session_id=sid,
                    sandbox_id=sb,
                    kind="turn.start",
                    payload={"request_id": "explicit", "agent_id": "private"},
                )
        assert await s.scalar(text("SELECT count(*) FROM workbench_commands")) == 1


async def test_long_lived_target_does_not_create_an_assignment_or_reserve_budget(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        for source in ("client_context", "original_input"):
            req = handover(sid)
            getattr(req, source)["agent_id"] = str(uuid4())
            with pytest.raises(upper.AgentUnavailable):
                await Ledger(repo).handover(req, owner_actor_id=OWNER)
        assert (await repo.get_session(sid))["wheel"] == "user"
        assert await s.scalar(text("SELECT count(*) FROM workbench_tasks")) == 0
        assert await s.scalar(text("SELECT count(*) FROM workbench_commands")) == 0


async def test_same_owner_same_text_cannot_exchange_assignments(db):
    _, _, first = await seed(db)
    _, _, other = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        service = SessionService(repo)
        _, a = await platform_turn(service, first, OWNER, "same question", "first")
        _, b = await platform_turn(service, other, OWNER, "same question", "second")
        async with repo.transaction():
            await s.execute(
                text("""UPDATE workbench_commands dest
                    SET payload=jsonb_set(dest.payload,'{agent_dispatch}',src.payload->'agent_dispatch')
                    FROM workbench_commands src WHERE dest.id=:a AND src.id=:b"""),
                {"a": a["command_id"], "b": b["command_id"]},
            )
            await repo.acquire_leases(runner_id="worker", ttl_seconds=30)
            [cmd] = await repo.claim_commands(claimed_by="worker")
            assert str(cmd["id"]) == str(b["command_id"])
            await repo.require_dispatch(cmd, begin=True)
        assert (await service.lookup_turn(OWNER, "first"))[
            "status"
        ] == "verification_required"
        assert (await service.lookup_turn(OWNER, "second"))["session_id"] == b[
            "session_id"
        ]


async def test_host_notification_cannot_manufacture_a_dispatch_receipt(db):
    fake = FakeAppServer()
    await fake.start()
    runner, sb, sid, thread = await _started(db, fake)
    try:
        link = runner.links[sb]
        names = (
            "turn/requested",
            "turn/accepted",
            "turn/cancelled",
            "agent/assigned",
            "agent/paused",
            "attempt/opened",
            "approval/policy",
            "agent/localPermission",
            "command/verification_required",
        )
        for name in names:
            await link.on_notification(
                name,
                {
                    "threadId": thread,
                    "request_id": "injected",
                    "turn": {"id": "unknown"},
                    "agent_dispatch": {"definition_id": DEFAULT},
                },
            )
        await link.on_notification(
            "item/completed",
            {
                "threadId": thread,
                "turnId": "real",
                "item": {"type": "agentMessage", "text": "turn/accepted"},
            },
        )
        async with db() as s:
            repo = WorkbenchRepository(s)
            assert not await repo.list_record_events(session_id=sid, types=names)
            [message] = await repo.list_record_events(
                session_id=sid, types=("item/completed",)
            )
            assert message["payload"]["item"]["text"] == "turn/accepted"
    finally:
        await close(runner)
        await fake.close()


@pytest.mark.usefixtures("registration_organizations")
async def test_registered_personal_identity_never_becomes_the_default(db):
    from uuid import UUID

    from test_personal_agents_db import act, agents, call, individual, register

    who = await individual(db, UUID(OWNER))
    private = (await call(db, agents.change, who, register(DEFAULT))).current
    _, _, sid = await seed(db, kind="expert")
    for action in (None, "disable", "retire"):
        if action:
            private = (await call(db, agents.change, who, act(private, action))).current
        assert upper.runtime.select().definition_id == DEFAULT
        with pytest.raises(upper.AgentUnavailable):
            upper.runtime.select(target=str(private.agent_id))
        async with db() as session:
            request = handover(sid)
            request.client_context.update(
                agent_target=DEFAULT,
                agent_id=str(private.agent_id),
                agent_revision=private.revision,
            )
            with pytest.raises(upper.AgentUnavailable):
                await Ledger(WorkbenchRepository(session)).handover(
                    request, owner_actor_id=OWNER
                )
            for table in (
                "workbench_tasks",
                "workbench_commands",
                "workbench_calls",
                "workbench_budget_ledger",
            ):
                assert not await session.scalar(text(f"SELECT count(*) FROM {table}"))


async def test_platform_registration_cannot_replace_default_or_reserve(db):
    from test_special_agents_db import agents, appoint, call, draft, employee

    staff = await employee(db)
    scope = await appoint(db, staff)
    row = (await call(db, agents.save, staff, draft(scope, DEFAULT))).current
    _, _, sid = await seed(db, kind="expert")
    assert upper.runtime.select().definition_id == DEFAULT
    with pytest.raises(upper.AgentUnavailable):
        upper.runtime.select(target=str(row.agent_id))
    async with db() as session:
        request = handover(sid)
        request.client_context.update(
            agent_target=DEFAULT,
            agent_id=str(row.agent_id),
            agent_revision=row.revision,
        )
        with pytest.raises(upper.AgentUnavailable):
            await Ledger(WorkbenchRepository(session)).handover(
                request, owner_actor_id=OWNER
            )
        for table in (
            "workbench_tasks",
            "workbench_commands",
            "workbench_calls",
            "workbench_budget_ledger",
        ):
            assert not await session.scalar(text(f"SELECT count(*) FROM {table}"))
