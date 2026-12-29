"""Concurrent allocations on both project lanes obey one commission limit."""

import asyncio
from decimal import Decimal

import pytest
from test_workbench_ledger_db import OWNER, handover, seed
from test_workbench_ledger_db import db as db

from app.application.workbench.ledger import Ledger
from app.application.workbench.session_service import SessionService
from app.domain.workbench.ai_roles import EXECUTOR, NO_AI
from app.domain.workbench.errors import BudgetExhausted
from app.domain.workbench.models import Budget
from app.domain.workbench.states import AttemptState, TaskState
from app.infrastructure.workbench.repository import WorkbenchRepository


async def test_two_lanes_share_the_last_segment_and_only_confirmed_usage_frees_it(db):
    root, child = await make_lanes(db, "10", "8")

    async def request(task):
        async with db() as s:
            return (
                await Ledger(WorkbenchRepository(s)).open_attempt(
                    task,
                    human_role="not_required",
                    ai_role=NO_AI,
                    step_id="read",
                    step_version="1",
                    reserve=Decimal("6"),
                )
            )["attempt_id"]

    answers = await asyncio.gather(
        request(root), request(child), return_exceptions=True
    )
    assert sum(isinstance(v, BudgetExhausted) for v in answers) == 1, answers
    failed = next(i for i, v in enumerate(answers) if isinstance(v, BudgetExhausted))
    other = (root, child)[failed]
    live = answers[1 - failed]
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            account = await repo.commission_budget(other)
            assert account.root == root and account.held == 6 and account.used == 0
            assert account.ceiling == 10 and account.members == 2
            assert not await repo.list_attempts(other)
        ledger = Ledger(repo)
        await ledger.attempt_transition(live, AttemptState.RUNNING)
        await ledger.attempt_transition(
            live, AttemptState.COMPLETED, consumed=Decimal("4")
        )
    assert await request(other)
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            account = await repo.commission_budget(root)
            assert account.held == 6 and account.used == 4
            assert account.offer("10", "0.01")["exceeds"]
            assert account.offer("11", "1")["increase"]
            assert account.offer(None, "1")["increase"]
            with pytest.raises(BudgetExhausted):
                account.authorize(Budget(currency="USD"), Decimal("0"))


async def make_lanes(db, limit, portion):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        ledger = Ledger(repo)
        project_id = str((await repo.get_session(sid))["project_id"])
        sibling = await SessionService(repo).start(
            owner_actor_id=OWNER, kind="expert", project_id=project_id, title="matching"
        )
        req = handover(sibling["session_id"], budget=limit).model_copy(
            update=dict(profile_id="FIND_EXPERT", profile_version="5")
        )
        root = (await ledger.handover(req, owner_actor_id=OWNER))["task_id"]
        child = (
            await ledger.handover(
                handover(sid, key="new-segment", budget=portion),
                owner_actor_id=OWNER,
                revision_of=root,
            )
        )["task_id"]
        assert not await repo.ledger_list(child)
        for task in (root, child):
            await ledger.transition(task, TaskState.VALIDATING)
            await ledger.transition(task, TaskState.QUEUED)

    return root, child


@pytest.mark.parametrize("race", [True, False])
async def test_capped_pending_instruction_shares_one_limit_and_releases_only_once(
    db, race
):
    from test_pending_method_usage_db import bounded_turn

    from app.application.workbench.instruction_requests import (
        record_instruction_receipt,
    )
    from app.domain.workbench.pricing import Usage

    root, child = await make_lanes(db, "100", "100")

    async def open_step(task, amount, meta=None):
        async with db() as session:
            ledger = Ledger(WorkbenchRepository(session))
            row = await ledger.open_attempt(
                task,
                human_role="not_required",
                ai_role=EXECUTOR if meta else NO_AI,
                step_id="work",
                step_version="1",
                reserve=Decimal(amount),
                meta=meta,
            )
            await ledger.attempt_transition(row["attempt_id"], AttemptState.RUNNING)
            return row["attempt_id"]

    paid = await open_step(root, 30)
    async with db() as session:
        await Ledger(WorkbenchRepository(session)).attempt_transition(
            paid, AttemptState.COMPLETED, consumed=Decimal(30), turn_id="settled"
        )
    pending = await open_step(root, 20, bounded_turn(20, "original"))
    async with db() as session:
        repo = WorkbenchRepository(session)
        await Ledger(repo).attempt_transition(pending, AttemptState.FAILED)
        async with repo.transaction():
            before = await repo.commission_budget(child)
            assert before.pending == 1 and before.held == 20 and before.used == 30
            assert Decimal(before.offer("100", "30")["available"]) == 50
    if race:
        rows = await asyncio.gather(
            open_step(root, 30), open_step(child, 30), return_exceptions=True
        )
        assert sum(isinstance(row, BudgetExhausted) for row in rows) == 1
        assert sum(isinstance(row, str) for row in rows) == 1
    async with db() as session:
        repo = WorkbenchRepository(session)
        for _ in range(2):
            await record_instruction_receipt(
                repo,
                OWNER,
                root,
                pending,
                turn_id="original",
                response_id="final",
                usage=Usage(input=12),
            )
        async with repo.transaction():
            final = await repo.commission_budget(root)
            assert final.used == 42 and final.pending == 0
            assert Decimal(final.offer("100", "1")["available"]) == (28 if race else 58)
