"""Rate limits must stay inside the runtime Redis command allow-list."""

import asyncio
from unittest.mock import create_autospec

import pytest
from records_rate_support import ACL, SlotStore, restricted_clients
from redis.asyncio import Redis

from app.infrastructure.workbench import agent_limiter
from app.infrastructure.workbench.agent_limiter import consume_window

_ALLOWED = {"INCR", "EXPIRE", "MULTI", "EXEC"}


class RecordingRedis:
    def __init__(self):
        self.commands = []
        self.values = {}
        self.expiry = {}

    def pipeline(self, transaction=False):
        return RecordingPipeline(self, transaction)


class RecordingPipeline:
    def __init__(self, redis, transaction):
        self.redis = redis
        self.transaction = transaction
        self.ops = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def incr(self, key):
        self.ops.append(("INCR", key))
        return self

    def expire(self, key, seconds, nx=False):
        self.ops.append(("EXPIRE", key, seconds, nx))
        return self

    async def execute(self):
        if self.transaction:
            self.redis.commands.append("MULTI")
        results = []
        for name, *args in self.ops:
            self.redis.commands.append(name)
            if name == "INCR":
                key = args[0]
                self.redis.values[key] = self.redis.values.get(key, 0) + 1
                results.append(self.redis.values[key])
            else:
                key, seconds, nx = args
                if not (nx and key in self.redis.expiry):
                    self.redis.expiry[key] = seconds
                results.append(1)
        if self.transaction:
            self.redis.commands.append("EXEC")
        return results


@pytest.fixture
def clock(monkeypatch):
    now = {"value": 1_700_000_000}

    def read():
        return now["value"]

    monkeypatch.setattr(agent_limiter.time, "time", read)
    return now


async def test_window_uses_only_allowlisted_commands_and_recovers(clock):
    recording = RecordingRedis()
    redis = create_autospec(Redis, instance=True)
    redis.pipeline.side_effect = recording.pipeline
    allowed = [
        await consume_window(redis, "owner", seconds=60, limit=2) for _ in range(2)
    ]
    blocked = await consume_window(redis, "owner", seconds=60, limit=2)
    clock["value"] += 60
    recovered = await consume_window(redis, "owner", seconds=60, limit=2)

    assert allowed == [True, True]
    assert blocked is False
    assert recovered is True
    assert set(recording.commands) <= _ALLOWED
    assert set(recording.commands) >= {"INCR", "EXPIRE", "MULTI", "EXEC"}
    first_key, later_key = list(recording.values)
    assert first_key != later_key
    assert recording.values[first_key] == 3
    assert recording.values[later_key] == 1
    assert recording.expiry == {first_key: 60, later_key: 60}


def test_runtime_acl_allows_the_recorded_commands():
    if not ACL.is_file():
        pytest.skip("sunmoonun Redis provisioning source is not checked out")
    text = ACL.read_text()
    for command in ("+incr", "+expire", "+multi", "+exec", "+set", "+mget"):
        assert command in text


async def test_records_window_recovers_one_per_expiry_and_denials_do_not_extend_it():
    slots = SlotStore()
    db = create_autospec(Redis, instance=True)
    db.mget.side_effect = slots.mget
    db.set.side_effect = slots.set
    allow = agent_limiter.allow_records_call
    assert await allow(db, "owner", 2)
    slots.now = 30
    assert await allow(db, "owner", 2)
    slots.now = 59
    assert not await allow(db, "owner", 2)
    assert await allow(db, "other", 2)
    slots.now = 60
    assert await allow(db, "owner", 2)
    assert not await allow(db, "owner", 2)
    slots.now = 90
    assert await allow(db, "owner", 2)
    assert not await allow(db, "owner", 2)
    assert all("owner" not in k and "other" not in k for k in slots.expiry)
    for _ in range(65):
        assert await allow(db, "bulk", 65)
    assert not await allow(db, "bulk", 65)


async def test_records_window_is_shared_across_clients_with_the_application_acl():
    allow = agent_limiter.allow_records_call
    async with restricted_clients() as clients:
        allowed = await asyncio.gather(*(allow(r, "owner", 3) for r in clients * 8))
        assert sum(allowed) == 3
        assert not await allow(clients[0], "owner", 3)
        assert await allow(clients[1], "other", 3)
