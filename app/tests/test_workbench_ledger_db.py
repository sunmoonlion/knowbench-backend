"""账房的数据库级行为（AT-01/02/05/06/07/12/13/14 的载体）。同 test_agent_reliability_db：真迁移链、每个测试独立 schema。"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import uuid
from contextlib import asynccontextmanager
from datetime import UTC
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from bound_session_fixture import seed_bound_session
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.application.workbench.ledger import Ledger
from app.application.workbench.session_service import SessionService
from app.domain.workbench.ai_roles import NO_AI
from app.domain.workbench.engine_release import CODEX_VERSION, LINK_VERSION
from app.domain.workbench.errors import (
    IdempotencyConflict,
    InteractionRejected,
    NotFound,
    RootOutsideWhitelist,
    StaleStateVersion,
    WheelHeldByOther,
)
from app.domain.workbench.models import HandoverRequest, InteractionPrompt
from app.domain.workbench.states import (
    AttemptState,
    InvalidTransition,
    TaskState,
    WaitingReason,
)
from app.infrastructure.storage.postgres import make_session_factory
from app.infrastructure.workbench.repository import WorkbenchRepository

ROOT = Path(__file__).resolve().parents[1]


def migrate(connection):
    with Operations.context(MigrationContext.configure(connection)):
        for path in sorted((ROOT / "alembic/versions").glob("20*.py")):
            spec = importlib.util.spec_from_file_location(path.stem, path)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.upgrade()


@pytest_asyncio.fixture
async def db():
    from mcp_services_fixture import publish

    async with workbench_database() as factory:
        with pytest.MonkeyPatch.context() as overrides:
            async with factory.begin() as session:
                await publish(session, overrides)
            yield factory


@pytest_asyncio.fixture
async def empty_db():
    async with workbench_database() as factory:
        yield factory


@asynccontextmanager
async def workbench_database():
    url = os.environ.get("AGENT_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set AGENT_TEST_DATABASE_URL to run PostgreSQL workbench tests")
    assert url.rsplit("/", 1)[-1].endswith("_tests")
    schema = "wb_test_" + uuid.uuid4().hex
    sync = create_engine(url.replace("postgresql://", "postgresql+psycopg://"))
    with sync.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        migrate(connection)
    engine = create_async_engine(
        url.replace("postgresql://", "postgresql+asyncpg://"),
        connect_args={"server_settings": {"search_path": schema}},
    )
    factory = make_session_factory(engine)
    try:
        # A normal deployed gateway has published the current control and read operations.
        # Registration tests can delete individual versions to exercise withdrawal.
        from app.application.workbench.gateway_helpers import helper_revisions
        from app.infrastructure.workbench.service_functions import register_revision

        async with factory() as session:
            for revision in helper_revisions().values():
                await register_revision(session, revision)
        yield factory
    finally:
        await engine.dispose()

        def drop_schema():
            with sync.begin() as connection:
                connection.execute(text("SET LOCAL lock_timeout = '20s'"))
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))

        # An async session returning its connection must be able to finish while
        # PostgreSQL waits for the schema lock during test teardown.
        try:
            await asyncio.to_thread(drop_schema)
        finally:
            sync.dispose()


OWNER = str(uuid.uuid4())
OTHER = str(uuid.uuid4())


class FixtureOperations(WorkbenchRepository):
    """Test-only reviewer for synthetic services which have no deployment."""

    def __init__(self, session, operations):
        super().__init__(session)
        self.operations = operations

    async def personal_mcp_services(self, owner, *, lock=False, service_id=None):
        directory = await super().personal_mcp_services(
            owner, lock=lock, service_id=service_id
        )
        self.default_catalog.replace(self.operations)
        return directory


async def seed(
    factory,
    *,
    kind="work",
    owner=OWNER,
    root="/home/u/research/proj",
    device_id=None,
    operations=(),
):
    async with factory() as s:
        repo = (
            FixtureOperations(s, operations) if operations else WorkbenchRepository(s)
        )
        async with repo.transaction():
            env = await repo.register_environment(
                owner_actor_id=owner,
                name="laptop",
                device_id=device_id or str(uuid.uuid4()),
                agent_version=LINK_VERSION,
                codex_version=CODEX_VERSION,
                roots=["/home/u/research"],
                ceiling={"sandbox": "workspace-write", "network": False},
            )
            sb = await repo.register_sandbox(
                owner_actor_id=owner,
                app_server_url="ws://sandbox:47800",
                token_ref="secret/x",
                codex_version=CODEX_VERSION,
            )
        sid = (
            await seed_bound_session(
                repo,
                kind=kind,
                owner_actor_id=owner,
                environment_id=env,
                sandbox_id=sb,
                project_root=root,
            )
        )["session_id"]
        return env, sb, sid


def handover(sid, key="k-0000-0001", budget="10", text="核对 2025 年报附注"):
    return HandoverRequest(
        idempotency_key=key,
        session_id=sid,
        profile_id="DATA_QUERY",
        original_input={"text": text},
        budget_limit=Decimal(budget),
    )


async def test_handover_creates_task_and_moves_wheel_atomically(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        r = await Ledger(repo).handover(handover(sid), owner_actor_id=OWNER)
        assert r["created"] and r["state"] == TaskState.RECEIVED
        sess = await repo.get_session(sid)
        assert (
            sess["wheel"] == "runtime" and str(sess["active_task_id"]) == r["task_id"]
        )
        types = [e["type"] for e in await repo.list_events(session_id=sid)]
        assert sess["kind"] == "expert"
        assert types == [
            "session/created",
            "task/received",
            "wheel/handover",
        ]
        # 用户在 runtime 期间不能发 turn（AT-06）
        with pytest.raises(WheelHeldByOther):
            await SessionService(repo).assert_user_may_drive(sid, owner_actor_id=OWNER)


async def test_idempotent_handover_same_and_different_digest(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        led = Ledger(WorkbenchRepository(s))
        a = await led.handover(handover(sid), owner_actor_id=OWNER)
        b = await led.handover(handover(sid), owner_actor_id=OWNER)
        assert a["task_id"] == b["task_id"] and b["created"] is False  # AT-01
        with pytest.raises(IdempotencyConflict):  # AT-02
            await led.handover(handover(sid, text="别的问题"), owner_actor_id=OWNER)


async def test_second_handover_while_task_runtime_holds_wheel_is_refused(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        led = Ledger(WorkbenchRepository(s))
        await led.handover(handover(sid), owner_actor_id=OWNER)
        with pytest.raises(WheelHeldByOther):
            await led.handover(handover(sid, key="k-0000-0002"), owner_actor_id=OWNER)


async def test_other_user_cannot_touch_session_or_task(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        with pytest.raises(NotFound):
            await led.handover(
                handover(sid), owner_actor_id=OTHER
            )  # AT-05：不泄露存在性
        r = await led.handover(handover(sid), owner_actor_id=OWNER)
        with pytest.raises(NotFound):
            await led.task_view(r["task_id"], owner_actor_id=OTHER)
        with pytest.raises(NotFound):
            await led.request_cancel(
                r["task_id"], control="runtime", owner_actor_id=OTHER
            )


@pytest.mark.parametrize(
    "kind", ["project", "session", "task", "environment", "sandbox"]
)
async def test_rejected_lookup_does_not_lock_another_owners_row(db, kind):
    environment, sandbox, sid = await seed(db, kind="expert")
    async with db() as setup:
        repo = WorkbenchRepository(setup)
        task = await Ledger(repo).handover(handover(sid), owner_actor_id=OWNER)
        project = (await repo.get_session(sid))["project_id"]
    ids = {
        "session": sid,
        "task": task["task_id"],
        "project": str(project),
        "environment": environment,
        "sandbox": sandbox,
    }
    async with db() as outsider, db() as original:
        browser = WorkbenchRepository(outsider, browser_view=True)
        read = {
            "session": browser.get_session,
            "task": browser.get_task,
            "project": browser.get_project,
            "environment": browser.get_environment,
            "sandbox": browser.get_sandbox,
        }[kind]
        with pytest.raises(NotFound):
            await read(ids[kind], owner_actor_id=OTHER, for_update=True)
        with pytest.raises(NotFound):
            await read(ids[kind], owner_actor_id="", for_update=True)
        # Keep the denied transaction open while the actual owner obtains its lock.
        table = "sandboxes" if kind == "sandbox" else kind + "s"
        lock = text(
            f"SELECT id FROM workbench_{table} WHERE id=:id FOR UPDATE SKIP LOCKED"
        )
        assert await original.scalar(lock, {"id": ids[kind]}) is not None
        await original.rollback()

        # A valid request still serializes concurrent changes. No SQL-only field leaks.
        record = await read(ids[kind], owner_actor_id=OWNER, for_update=True)
        assert str(record["id"]) == ids[kind] and "managed_trial" not in record
        assert await original.scalar(lock, {"id": ids[kind]}) is None


async def test_project_root_must_be_inside_environment_roots(db):
    with pytest.raises(RootOutsideWhitelist):
        await seed(db, root="/etc")


async def test_terminal_state_returns_wheel_and_cancels_pending_interactions(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        t = (await led.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await led.transition(t, TaskState.VALIDATING)
        await led.transition(t, TaskState.QUEUED)
        it = await led.open_interaction(
            t,
            kind="input",
            prompt=InteractionPrompt(title="澄清", question="哪一年？"),
            waiting_reason=WaitingReason.INPUT,
        )
        await led.transition(t, TaskState.CANCELLED, reason={"by": "test"})
        sess = await repo.get_session(sid)
        assert sess["wheel"] == "user" and sess["active_task_id"] is None
        assert (await repo.get_interaction(it["interaction_id"]))[
            "status"
        ] == "cancelled"
        with pytest.raises(InteractionRejected):
            await led.respond_interaction(
                it["interaction_id"],
                token=it["token"],
                response={"answer": "2025"},
                owner_actor_id=OWNER,
            )
        # 终态不可出（I5）
        with pytest.raises(InvalidTransition):
            await led.transition(t, TaskState.QUEUED)


async def test_interaction_consumption_is_atomic_and_single_use(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        led = Ledger(WorkbenchRepository(s))
        t = (await led.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await led.transition(t, TaskState.VALIDATING)
        it = await led.open_interaction(
            t,
            kind="input",
            prompt=InteractionPrompt(title="澄清", question="哪一年？"),
            waiting_reason=WaitingReason.INPUT,
        )
        with pytest.raises(InteractionRejected):
            await led.respond_interaction(
                it["interaction_id"],
                token="wrong-token-wrong-token",
                response={},
                owner_actor_id=OWNER,
            )
        with pytest.raises(NotFound):
            await led.respond_interaction(
                it["interaction_id"],
                token=it["token"],
                response={},
                owner_actor_id=OTHER,
            )
        ok = await led.respond_interaction(
            it["interaction_id"],
            token=it["token"],
            response={"answer": "2025"},
            owner_actor_id=OWNER,
        )
        assert ok["state"] == TaskState.QUEUED
        with pytest.raises(InteractionRejected):  # 重复消费
            await led.respond_interaction(
                it["interaction_id"],
                token=it["token"],
                response={"answer": "2025"},
                owner_actor_id=OWNER,
            )


async def test_concurrent_interaction_responses_only_one_wins(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        led = Ledger(WorkbenchRepository(s))
        t = (await led.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await led.transition(t, TaskState.VALIDATING)
        it = await led.open_interaction(
            t,
            kind="input",
            prompt=InteractionPrompt(title="澄清", question="?"),
            waiting_reason=WaitingReason.INPUT,
        )

    async def respond():
        async with db() as s2:
            try:
                await Ledger(WorkbenchRepository(s2)).respond_interaction(
                    it["interaction_id"],
                    token=it["token"],
                    response={"answer": "x"},
                    owner_actor_id=OWNER,
                )
                return "ok"
            except (InteractionRejected, StaleStateVersion):
                return "rejected"

    results = await asyncio.gather(*(respond() for _ in range(6)))
    assert results.count("ok") == 1


async def test_unconfirmed_file_retry_holds_project_without_offering_another_turn(db):
    from app.application.workbench.turn import TurnResult

    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        tid = (await led.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await led.transition(tid, TaskState.VALIDATING)
        await led.transition(tid, TaskState.QUEUED)
        aid = (
            await led.open_attempt(
                tid,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="rewrite",
                step_version="1",
                reserve=Decimal("0.5"),
            )
        )["attempt_id"]
        await led.attempt_transition(aid, AttemptState.RUNNING)
        result = TurnResult(
            turn_id="turn-1",
            final_text="unconfirmed",
            tokens={},
            cost=Decimal("0.10"),
            file_retry_blocked=True,
            environment_lost=True,
        )
        async with repo.transaction():
            task = await repo.get_task(tid, for_update=True)
            assert await led.hold_file_retry(task, aid, result) == TaskState.FAILED
        task = await repo.get_task(tid)
        assert (
            task["original_input"]["client_context"]["turn_open"]["attempt_id"] == aid
        )
        assert not task["active_interaction_id"]
        assert (await repo.get_attempt(aid))["refs"]["usage_pending"]
        assert Decimal(task["budget"]["reserved"]) == Decimal("0.5")


async def test_budget_hard_stop_enters_waiting_resource_and_topup_resumes(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        t = (await led.handover(handover(sid, budget="1.0"), owner_actor_id=OWNER))[
            "task_id"
        ]
        await led.transition(t, TaskState.VALIDATING)
        await led.transition(t, TaskState.QUEUED)
        a = (
            await led.open_attempt(
                t,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="rewrite",
                step_version="1",
                reserve=Decimal("0.5"),
            )
        )["attempt_id"]
        assert (await repo.get_task(t))["state"] == TaskState.RUNNING
        await led.attempt_transition(a, AttemptState.RUNNING, turn_id="turn-1")
        await led.attempt_transition(
            a,
            AttemptState.BUDGET_EXCEEDED,
            consumed=Decimal("1.0"),
            tokens={"input": 9000, "output": 100},
        )
        task = await repo.get_task(t)
        assert (
            task["state"] == TaskState.WAITING
            and task["waiting_reason"] == WaitingReason.RESOURCE
        )
        assert (
            task["active_attempt_id"] is None
            and task["budget"]["used"] == "1.0"
            and task["budget"]["reserved"] == "0"
        )
        pending = await repo.list_interactions(session_id=sid, status="pending")
        assert len(pending) == 1 and pending[0]["kind"] == "resource"
        token = next(
            e["payload"]["token"]
            for e in await repo.list_events(session_id=sid)
            if e["type"] == "interaction/opened"
        )
        from app.application.workbench.expert_desk import ExpertDesk

        iid = str(pending[0]["id"])
        review = await ExpertDesk(repo).review(iid, owner_actor_id=OWNER)
        assert review["subject"]["budget"]["left"] == "0.00"
        confirmation = {"limit": "3.00", "segment_limit": "3.00"}
        snapshot = review["subject"]["digest"]
        for invalid in (
            {},
            {
                "decision": "topup",
                "amount": "2",
                "answer": {"limit": "33.00", "segment_limit": "3.00"},
            },
            {"decision": "topup", "amount": "2"},
            {
                "decision": "topup",
                "amount": "2",
                "answer": confirmation,
                "extra": False,
            },
            {"decision": "resume_budget"},
            {"decision": "adjust", "answer": {"text": "别改已签署指令"}},
            {"decision": "topup"},
            {"decision": "topup", "amount": "0"},
            {"decision": "topup", "amount": "abc"},
            {"decision": "topup", "amount": "1000000000000"},
        ):
            with pytest.raises(InteractionRejected):
                await led.respond_interaction(
                    str(pending[0]["id"]),
                    token=token,
                    response=invalid,
                    subject_digest=snapshot,
                    owner_actor_id=OWNER,
                )
            assert (await repo.get_task(t))["state"] == TaskState.WAITING
            assert (await repo.get_interaction(str(pending[0]["id"])))[
                "status"
            ] == "pending"
        r = await led.respond_interaction(
            str(pending[0]["id"]),
            token=token,
            response={"decision": "topup", "amount": "2", "answer": confirmation},
            subject_digest=snapshot,
            owner_actor_id=OWNER,
        )
        assert r["state"] == TaskState.QUEUED
        task = await repo.get_task(t)
        assert Decimal(task["budget"]["limit"]) == 3
        receipt = await ExpertDesk(repo).review(iid, owner_actor_id=OWNER)
        assert receipt["decision"]["budget_receipt"] == {
            "amount": "2.00",
            **confirmation,
        }
        entries = [e["entry"] for e in await repo.ledger_list(t)]
        assert entries == ["topup", "reserve", "consume", "topup"]


async def test_declining_topup_fails_task_and_returns_wheel(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        t = (await led.handover(handover(sid, budget="1.0"), owner_actor_id=OWNER))[
            "task_id"
        ]
        await led.transition(t, TaskState.VALIDATING)
        await led.transition(t, TaskState.QUEUED)
        a = (
            await led.open_attempt(
                t,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="s",
                step_version="1",
            )
        )["attempt_id"]
        await led.attempt_transition(a, AttemptState.RUNNING)
        await led.attempt_transition(
            a, AttemptState.BUDGET_EXCEEDED, consumed=Decimal("1.0")
        )
        pending = await repo.list_interactions(session_id=sid, status="pending")
        token = next(
            e["payload"]["token"]
            for e in await repo.list_events(session_id=sid)
            if e["type"] == "interaction/opened"
        )
        r = await led.respond_interaction(
            str(pending[0]["id"]),
            token=token,
            response={"decision": "stop"},
            owner_actor_id=OWNER,
        )
        assert r["state"] == TaskState.FAILED
        assert (await repo.get_session(sid))["wheel"] == "user"


async def test_cancel_vs_complete_only_one_terminal_wins(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        led = Ledger(WorkbenchRepository(s))
        t = (await led.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await led.transition(t, TaskState.VALIDATING)
        await led.transition(t, TaskState.QUEUED)
        a = (
            await led.open_attempt(
                t,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="s",
                step_version="1",
            )
        )["attempt_id"]
        await led.attempt_transition(a, AttemptState.RUNNING)

    async def complete():
        async with db() as s2:
            led2 = Ledger(WorkbenchRepository(s2))
            try:
                await led2.attempt_transition(a, AttemptState.COMPLETED)
                await led2.transition(t, TaskState.SUCCEEDED)
                return "succeeded"
            except Exception:
                return "lost"

    async def cancel():
        async with db() as s3:
            try:
                led3 = Ledger(WorkbenchRepository(s3))
                r = await led3.request_cancel(
                    t, control="runtime", owner_actor_id=OWNER
                )
                # 取消直接收成终态，不等编排落实（0034 §三.1）
                return "cancelled" if r["state"] == TaskState.CANCELLED else "noop"
            except Exception:
                return "lost"

    results = await asyncio.gather(complete(), cancel())
    async with db() as s4:
        final = (await WorkbenchRepository(s4).get_task(t))["state"]
    winners = [x for x in results if x in ("succeeded", "cancelled")]
    assert len(winners) == 1, results  # 只有一个终态胜出（AT-13）
    assert final == (
        TaskState.SUCCEEDED if winners[0] == "succeeded" else TaskState.CANCELLED
    )


async def test_restart_can_rebuild_nonterminal_state(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        led = Ledger(WorkbenchRepository(s))
        t = (await led.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await led.transition(t, TaskState.VALIDATING)
        await led.open_interaction(
            t,
            kind="input",
            prompt=InteractionPrompt(title="a", question="b"),
            waiting_reason=WaitingReason.INPUT,
        )
    async with db() as s2:  # 新进程视角
        repo = WorkbenchRepository(s2)
        open_tasks = await repo.list_tasks(owner_actor_id=OWNER, session_id=sid)
        assert await repo.list_tasks(owner_actor_id=OTHER, session_id=sid) == []
        assert [str(x["id"]) for x in open_tasks] == [t]
        assert (
            open_tasks[0]["state"] == TaskState.WAITING
            and open_tasks[0]["active_interaction_id"] is not None
        )
        assert (await repo.get_session(sid))["wheel"] == "runtime"
        assert len(await repo.list_interactions(session_id=sid, status="pending")) == 1


async def test_resumed_attempt_is_created_after_its_predecessor_ends(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as first, db() as next_driver:
        led = Ledger(WorkbenchRepository(first))
        task = (await led.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await led.transition(task, TaskState.VALIDATING)
        await led.transition(task, TaskState.QUEUED)
        previous = (
            await led.open_attempt(
                task,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="first",
                step_version="v1",
            )
        )["attempt_id"]
        await led.attempt_transition(previous, AttemptState.RUNNING)
        repo = WorkbenchRepository(next_driver)
        async with repo.transaction():
            # A driver can enter its transaction before its predecessor releases the task.
            await next_driver.scalar(text("select now()"))
            await led.attempt_transition(previous, AttemptState.COMPLETED)
            await led.transition(task, TaskState.QUEUED)
            following = (
                await Ledger(repo).open_attempt(
                    task,
                    human_role="not_required",
                    ai_role=NO_AI,
                    step_id="next",
                    step_version="v1",
                )
            )["attempt_id"]
            assert (await repo.get_attempt(previous))["ended_at"] <= (
                await repo.get_attempt(following)
            )["created_at"]


@pytest.mark.asyncio
async def test_stale_error_after_resume(db):
    from datetime import datetime, timedelta

    _, _, sid = await seed(db, kind="expert")
    period = datetime.now(UTC)
    async with db() as session:
        repo = WorkbenchRepository(session)
        origin = (await Ledger(repo).handover(handover(sid), owner_actor_id=OWNER))[
            "task_id"
        ]
        async with repo.transaction():
            await repo.create_duty(
                origin, {"match_budget": {"limit": "1", "currency": "CNY"}}, period
            )
            await repo.approve_duty_output(origin, {"sample": True})
        (observed,) = await repo.due_duties(period)
        before = await repo.duty(origin)
        for paused in (True, False):
            async with repo.transaction():
                await repo.pause_duty(origin, paused)
        resumed = await repo.duty(origin)
        assert before is not None and resumed is not None
        assert resumed["state_revision"] != before["state_revision"]
        assert resumed["problem"] is None and not resumed["paused"]
        async with repo.transaction():
            await repo.delay_duty(
                origin,
                observed["next_at"],
                period + timedelta(minutes=5),
                "prior_attempt_failed",
                observed["state_revision"],
            )
        latest = await repo.duty(origin)
        assert latest is not None and latest["problem"] is None
        assert await repo.due_duties(period)


@pytest.mark.asyncio
async def test_duty_must_explicitly_opt_out_of_previous_delivery(db):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from app.application.workbench.expert_duties import next_period

    _, _, sid = await seed(db, kind="expert")
    period = datetime.now(UTC)
    async with db() as session:
        repo = WorkbenchRepository(session)
        origin = (await Ledger(repo).handover(handover(sid), owner_actor_id=OWNER))[
            "task_id"
        ]
        async with repo.transaction():
            await repo.create_duty(
                origin, {"match_budget": {"currency": "CNY", "limit": "1"}}, period
            )
        assert not await repo.due_duties(period)
        async with repo.transaction():
            await session.execute(
                text(
                    """update workbench_expert_duties set paused=true, config=config || '{"output": null,"match_budget": null}'::jsonb where origin=:id"""
                ),
                {"id": origin},
            )
            await repo.confirm_duty_budget(origin, {"currency": "CNY", "limit": "1"})
        assert not await repo.due_duties(period)
        async with repo.transaction():
            await repo.pause_duty(origin, False)
        assert not await repo.due_duties(period - timedelta(seconds=1))
        (window,) = await repo.due_duties(period)
        assert window["next_at"] == period
        row = await repo.duty(origin)
        assert row and row["config_revision"] == 2
        async with repo.transaction():
            await repo.delay_duty(
                origin,
                period,
                period + timedelta(minutes=1),
                "temporarily_offline",
                window["state_revision"],
            )
        assert not await repo.due_duties(period)
        assert await repo.due_duties(period + timedelta(minutes=1))
    local = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York"), fold=0)
    assert next_period(local, 1) == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
