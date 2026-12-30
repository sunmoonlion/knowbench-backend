"""A restarted or concurrent reconciler settles the original root budget exactly once."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import text
from test_formal_script_execution_db import script_setup, status
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db

from app.application.workbench import script_budget
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import IdempotencyConflict
from app.domain.workbench.execution_receipts import Usage
from app.domain.workbench.script_pricing import rated_usage
from app.infrastructure.workbench.repository import WorkbenchRepository


async def test_root_script_reservation_and_late_reconciliation(db):
    req, factory, conductor, _ = await script_setup(db)
    await conductor.advance(str(req.run_id))
    action = (await status(db, req, factory))["actions"][0]
    call_id = action["call_id"]
    quote = action["subject"]["script_quote"]
    maximum = Decimal(quote["maximum"])
    async with db() as session:
        repo = WorkbenchRepository(session)
        call = await repo.capability_call(OWNER, call_id)
        # Start at the dispatch boundary to race the first two reservations.
        async with repo.transaction():
            await repo.update_call(OWNER, call_id, "dispatching", call["detail"])

    async def reserve():
        async with db() as session:
            await script_budget.reserve(
                WorkbenchRepository(session), OWNER, call_id, quote
            )

    await asyncio.gather(reserve(), reserve())
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            account = await repo.commission_budget(str(call["task_id"]))
            assert (
                account.pending == 1
                and account.local_pending
                and account.coverage_verified
            )
    raw = {"receipt_id": str(uuid4())}
    start = datetime.now(UTC)
    meter = Usage(
        run_id=call_id,
        executor_digest=quote["executor_digest"],
        state="ended",
        unit="container_second",
        started_at=start,
        finished_at=start + timedelta(seconds=12),
        evidence=raw,
        evidence_digest=digest(raw),
    )
    charge, evidence = rated_usage(quote, call_id, meter)
    assert charge == Decimal("0.12")

    async def settle(amount, proof=evidence):
        async with db() as session:
            await script_budget.settle(
                WorkbenchRepository(session),
                OWNER,
                call_id,
                amount=Decimal(amount),
                evidence=proof,
            )

    # An identifier alone cannot release the reservation. Neither can a real
    # meter paired with a different interval, run, or debit.
    for invalid in (
        {},
        {"run_id": call_id, **raw},
        {**evidence, "seconds": "6"},
        {**evidence, "meter": {**evidence["meter"], "run_id": str(uuid4())}},
        {**evidence, "stage": "before_provisioning"},
    ):
        with pytest.raises(IdempotencyConflict):
            await settle(charge, invalid)
    with pytest.raises(IdempotencyConflict):
        await settle("0.10")
    async with db() as session:
        repo = WorkbenchRepository(session)
        assert set(await repo.script_budget_entries(call_id)) == {"reserve"}
        task = await repo.get_task(str(call["task_id"]))
        assert Decimal(task["budget"]["reserved"]) == maximum
        assert Decimal(task["budget"]["used"]) == 0

    with pytest.raises(IdempotencyConflict):
        await settle(maximum + Decimal("0.1"))
    await asyncio.gather(settle("0.12"), settle("0.12"))
    with pytest.raises(IdempotencyConflict):
        await settle("0.13")
    async with db() as session:
        repo = WorkbenchRepository(session)
        entries = await repo.script_budget_entries(call_id)
        assert {k: v["amount"] for k, v in entries.items()} == {
            "reserve": maximum,
            "consume": Decimal("0.12"),
            "release": maximum - Decimal("0.12"),
        }
        task = await repo.get_task(str(call["task_id"]))
        assert Decimal(task["budget"]["used"]) == Decimal("0.12")
        assert Decimal(task["budget"]["reserved"]) == 0

        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        from test_workbench_ledger_db import ROOT

        def round_trip(conn):
            # Round-trip the dependent meters as well. No in-flight transfer or
            # funding decision may be dropped to test the old ledger format.
            scripts = ScriptDirectory(str(ROOT / "alembic"))
            revisions = []
            for key in ("20261120_0049", "20261218_0111", "20261218_0112"):
                revision = scripts.get_revision(key)
                assert revision
                revisions.append(revision.module)
            facts = text(
                "SELECT ref,owner,occurred,fact FROM workbench_meter_facts ORDER BY ref"
            )
            original = conn.execute(facts).all()
            assert any(str(row.ref) == str(call_id) for row in original)
            with Operations.context(MigrationContext.configure(conn)):
                for revision in reversed(revisions):
                    revision.downgrade()
                for revision in revisions:
                    revision.upgrade()
            assert conn.execute(facts).all() == original
            assert (
                conn.scalar(
                    text(
                        "SELECT count(*) FROM workbench_budget_ledger WHERE note='script-cost/v1:an ordinary historical note'"
                    )
                )
                == 1
            )

        async with repo.transaction():
            await repo.ledger_append(
                task_id=str(call["task_id"]),
                attempt_id=None,
                entry="topup",
                amount=Decimal("1"),
                note="script-cost/v1:an ordinary historical note",
            )
            connection = await session.connection()
            await connection.run_sync(round_trip)
        assert await repo.script_budget_entries(call_id) == entries
