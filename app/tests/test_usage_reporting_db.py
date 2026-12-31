"""Metering crosses the boundary exactly once even when the original ACK is lost."""

import asyncio
import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import OWNER, seed
from test_workbench_ledger_db import db as db

from app.application.workbench.usage_reporting import deliver, project
from app.domain.billing_usage import UsageAck, UsageRecord
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.usage_outbox import UsageQueue


async def record(db, session):
    connection = uuid4()
    price = uuid4()
    units = dict(input=123, cached_input=25, cache_write=6, output=9, total=163)
    async with db() as s, s.begin():
        await s.execute(
            text("""
          INSERT INTO auth_user(id,issuer,subject,roles,scopes,surface)
          VALUES (:owner,'https://issuer.test','owner','[]','[]','web')
        """),
            dict(owner=OWNER),
        )
        repo = WorkbenchRepository(s)
        event = await repo.append_event(
            session_id=session,
            kind="usage",
            event_type="thread/tokenUsage/updated",
            meter_connection_id=str(connection),
            payload=dict(
                threadId="private-thread",
                turnId="private-turn",
                prompt="private",
                cost=dict(
                    price=dict(source=str(price), provider="demo"),
                    currency="CNY",
                    model="m1",
                    call="0.000167",
                    turn_tokens=units,
                    call_tokens=units,
                ),
            ),
        )
    return UUID(event["id"]), connection, price


class Receiver:
    def __init__(self):
        self.lookups = []
        self.applied = None

    async def send(self, record: UsageRecord, *, lookup: bool) -> UsageAck | None:
        self.lookups.append(lookup)
        if lookup:
            return self.applied
        assert self.applied is None
        self.applied = UsageAck(
            reference=record.reference,
            recorded=datetime.now(UTC),
            evidence=record.evidence,
            nature="runtime_estimate"
            if record.meter.kind == "script"
            else "provider_estimate",
            amount=record.meter.estimate,
        )
        if record.meter.kind == "script":
            return self.applied
        raise TimeoutError("dropped after acceptance")


async def test_lost_receipt(db):
    _, _, session = await seed(db)
    ref, connection, price = await record(db, session)
    queue = UsageQueue(db)
    client = Receiver()
    result = await asyncio.gather(deliver(queue, client), deliver(queue, client))
    assert sorted(result) == [False, True]
    async with db() as s, s.begin():
        row = (
            (
                await s.execute(
                    text("""
          UPDATE workbench_usage_outbox SET next_check=now() RETURNING *
        """)
                )
            )
            .mappings()
            .one()
        )
        assert (
            row["ack"] is None
            and row["issue"] == "check_original"
            and row["attempts"] == 1
        )
        assert "private" not in json.dumps(row["fact"])
        r = project(dict(**row, issuer="https://issuer.test", subject="owner"))
        assert r.reference == ref and r.session == UUID(str(session)) and r.task is None
        assert r.meter.kind == "conversation" and r.meter.connection == connection
        assert r.meter.tariff == price and r.meter.units.cached_input == 25
    assert await deliver(queue, client)
    assert not await deliver(queue, client)
    assert client.lookups == [False, True]
    async with db() as s:
        row = (await s.execute(text("SELECT * FROM workbench_usage_outbox"))).one()
        assert (
            row.next_check is None
            and row.ack["reference"] == str(ref)
            and row.issue is None
        )


async def test_stale_worker_and_missing_evidence(db):
    _, _, session = await seed(db)
    await record(db, session)
    queue = UsageQueue(db)
    first = await queue.claim()
    assert first
    async with db() as s, s.begin():
        await s.execute(
            text("""
            UPDATE workbench_usage_outbox SET next_check=now(),fact=fact-'units'
        """)
        )
    client = Receiver()
    assert await deliver(queue, client)
    await queue.finish(first, None, "late")
    async with db() as s:
        assert (
            await s.scalar(text("SELECT issue FROM workbench_usage_outbox"))
            == "invalid_evidence"
        )
    assert not client.lookups


async def test_lost_receipt_and_lookup_timeout_never_reapply(db):
    _, _, session = await seed(db)
    ref, _, _ = await record(db, session)
    queue = UsageQueue(db)

    class DelayedReceiver(Receiver):
        async def send(self, record, *, lookup):
            if lookup and len(self.lookups) == 1:
                self.lookups.append(lookup)
                raise TimeoutError("lookup unavailable")
            return await super().send(record, lookup=lookup)

    receiver = DelayedReceiver()
    assert await deliver(queue, receiver)
    for _ in range(2):
        async with db() as s, s.begin():
            await s.execute(
                text(
                    "UPDATE workbench_usage_outbox SET next_check=now() WHERE ref=:ref"
                ),
                {"ref": ref},
            )
        assert await deliver(queue, receiver)
    assert receiver.lookups == [False, True, True]
    assert receiver.applied is not None and receiver.applied.reference == ref
    assert not await deliver(queue, receiver)


async def test_unexpected_failure_leaves_lease_and_does_not_classify_evidence(db):
    _, _, session = await seed(db)
    ref, _, _ = await record(db, session)
    queue = UsageQueue(db)

    class BrokenReceiver:
        async def send(self, record, *, lookup):
            assert not lookup and record.reference == ref
            raise RuntimeError("client defect")

    with pytest.raises(RuntimeError, match="client defect"):
        await deliver(queue, BrokenReceiver())
    async with db() as s:
        row = (
            await s.execute(
                text("SELECT * FROM workbench_usage_outbox WHERE ref=:ref"),
                {"ref": ref},
            )
        ).one()
        assert (
            row.attempts == 1
            and row.next_check
            and row.ack is None
            and row.issue == "awaiting_ack"
        )
    assert await queue.claim() is None


async def test_unconfirmed_report_with_no_matching_ack_stays_lookup_only(db):
    _, _, session = await seed(db)
    ref, _, _ = await record(db, session)
    queue = UsageQueue(db)

    class Unconfirmed(Receiver):
        async def send(self, record, *, lookup):
            assert record.reference == ref
            self.lookups.append(lookup)
            if not lookup:
                raise TimeoutError
            return None

    receiver = Unconfirmed()
    assert await deliver(queue, receiver)
    async with db() as s, s.begin():
        await s.execute(
            text("UPDATE workbench_usage_outbox SET next_check=now() WHERE ref=:ref"),
            {"ref": ref},
        )
    assert await deliver(queue, receiver)
    assert receiver.lookups == [False, True]
    async with db() as s:
        assert (
            await s.scalar(
                text(
                    "SELECT issue FROM workbench_usage_outbox WHERE ref=:ref AND ack IS NULL"
                ),
                {"ref": ref},
            )
            == "check_original"
        )
