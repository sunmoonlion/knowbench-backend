"""Fixed windows for onboarding, rolling per-account limits for workbench tools."""

import hashlib
import random
import time
from itertools import batched

from redis.asyncio import Redis


def _key(identity: str, seconds: int, now: int) -> str:
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    bucket = now // seconds
    return f"knowbench:agent-onboarding:{seconds}:{digest}:{bucket}"


async def consume_window(
    redis: Redis, identity: str, *, seconds: int, limit: int
) -> bool:
    now = int(time.time())
    key = _key(identity, seconds, now)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incr(key)
        pipe.expire(key, seconds, nx=True)
        count, _ = await pipe.execute()
    return int(count) <= limit


async def allow_pairing_ip(redis: Redis, source_ip: str) -> bool:
    minute = await consume_window(redis, f"pair-ip:{source_ip}", seconds=60, limit=5)
    hour = await consume_window(redis, f"pair-ip:{source_ip}", seconds=3600, limit=30)
    return minute and hour


async def allow_user_lookup(redis: Redis, owner: str) -> bool:
    return await consume_window(redis, f"lookup-user:{owner}", seconds=60, limit=5)


async def allow_user_lookup_failure(redis: Redis, owner: str) -> bool:
    return await consume_window(redis, f"lookup-fail:{owner}", seconds=3600, limit=20)


async def allow_install_issue(redis: Redis, owner: str) -> bool:
    return await consume_window(redis, f"install-issue:{owner}", seconds=3600, limit=10)


async def allow_records_call(redis: Redis, owner: str, limit: int) -> bool:
    """Every successful claim occupies one slot for 60 seconds on the server."""
    account = hashlib.sha256(owner.encode()).hexdigest()
    # MGET only skips occupied slots. SET NX is the decision across all workers.
    # Use one hash slot per owner and bound reads even for a large configured limit.
    for group in batched(range(limit), 64):
        keys = [f"knowbench:records:rate:{{{account}}}:{i}" for i in group]
        values = await redis.mget(keys)
        free = [k for k, v in zip(keys, values, strict=True) if v is None]
        random.shuffle(free)
        for key in free:
            if await redis.set(key, "1", nx=True, ex=60):
                return True
    return False
