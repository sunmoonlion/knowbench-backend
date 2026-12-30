"""One reservation per already claimed business call, across API and Runner."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import CapabilityOutcomeUnknown, call_trace
from app.domain.workbench.upstream_capacity import CALL_SECONDS, Reservation, Upstream

log = logging.getLogger(__name__)


class UpstreamBusy(Exception):
    """No connection attempt was made for this call."""


class ClaimChanged(Exception):
    """A different sender owns the claim, or the call is already closed."""


@asynccontextmanager
async def upstream_slot(
    repo: WorkbenchStore, owner: str, call_id: str, connection: dict[str, Any]
) -> AsyncIterator[None]:
    scope = Upstream.from_connection(connection, owner)
    # Include the reservation round trip in the local deadline. The database
    # reservation outlives this deadline and covers unexpected process death.
    deadline = asyncio.get_running_loop().time() + CALL_SECONDS
    async with asyncio.timeout(3), repo.transaction(independent=True):
        state = await repo.reserve_upstream(owner, call_id, scope)
    if state == Reservation.OBSOLETE:
        raise ClaimChanged
    if state == Reservation.OCCUPIED:
        raise UpstreamBusy
    try:
        try:
            async with asyncio.timeout_at(deadline):
                yield
        except TimeoutError as exc:
            raise CapabilityOutcomeUnknown("The upstream operation timed out") from exc
    finally:
        try:
            async with asyncio.timeout(3), repo.transaction(independent=True):
                await repo.release_upstream(owner, call_id)
        except Exception as exc:
            # Expiry frees capacity only. It never clears the original dispatch.
            log.warning(
                "upstream_slot_release_deferred call=%s type=%s",
                call_trace(str(call_id)),
                type(exc).__name__,
            )
