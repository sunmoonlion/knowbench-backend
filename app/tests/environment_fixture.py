"""Simulate a device heartbeat in an isolated test transaction."""

from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def simulate_presence(
    session: AsyncSession, environment_id: str, status: Literal["online", "offline"]
) -> None:
    updated = await session.scalar(
        text(
            "UPDATE workbench_environments SET status=:status, last_seen_at=now(), "
            "updated_at=now() WHERE id=:id RETURNING id"
        ),
        {"id": environment_id, "status": status},
    )
    assert str(updated) == str(environment_id)
