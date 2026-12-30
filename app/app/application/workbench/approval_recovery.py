"""Poll durable, unclaimed approvals without serializing slow upstream hosts."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from app.application.ports.workbench import WorkbenchStore, WorkbenchStores
from app.domain.workbench.capabilities import call_trace
from app.domain.workbench.upstream_capacity import BUDGET

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities

log = logging.getLogger(__name__)
# Leave room for another provider even if a slow one occupies its full quota.
RECOVERY_LIMIT = BUDGET.provider + 1


class ApprovalRecovery:
    def __init__(self, stores: WorkbenchStores) -> None:
        self.stores = stores
        self.active: dict[str, asyncio.Task[None]] = {}

    async def scan(self, factory: Callable[[WorkbenchStore], Capabilities]) -> None:
        if len(self.active) >= RECOVERY_LIMIT:
            return
        async with self.stores() as repo:
            pending = await repo.pending_dispatches()
        # Release the discovery transaction before claiming work. Every worker
        # has a private unit of work. Several replicas may observe the same id.
        for row in pending:
            if len(self.active) >= RECOVERY_LIMIT:
                break
            key = str(row["id"])
            if key not in self.active:
                job = asyncio.create_task(
                    self._recover(factory, row), name="approved-dispatch"
                )
                self.active[key] = job
                job.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        for key, active in self.active.items():
            if active is task:
                del self.active[key]
                break

    async def _recover(
        self, factory: Callable[[WorkbenchStore], Capabilities], row: dict[str, Any]
    ) -> None:
        try:
            async with self.stores() as repo:
                await factory(repo).delivery.dispatch_approved(
                    str(row["owner_actor_id"]), str(row["id"])
                )
        except Exception as exc:
            # Retry eligibility only if status and observed revision still match.
            # A committed dispatch can never be put back by a stale observer.
            try:
                async with self.stores() as repo:
                    await repo.record_call_poll(
                        row, "dispatch_check:" + type(exc).__name__[:80], 15
                    )
            except Exception as failure:
                log.warning(
                    "approval_check_deferred call=%s dispatch=%s poll=%s",
                    call_trace(str(row["id"])),
                    type(exc).__name__,
                    type(failure).__name__,
                )

    async def drain(self, *, cancel: bool = False) -> None:
        jobs = tuple(self.active.values())
        if cancel:
            for job in jobs:
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=cancel)
