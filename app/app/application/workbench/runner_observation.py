"""Report completed polling cycles without holding up the next lease renewal."""

import asyncio
import logging
import math
from datetime import datetime
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from app.application.ports.workbench import (
    COMMAND_BATCH,
    WorkbenchStore,
    WorkbenchStores,
)
from app.application.workbench import collaboration_runtime
from app.domain.workbench.engine_observation import EnginePulse
from app.domain.workbench.engine_release import CODEX_VERSION, LINK_VERSION

log = logging.getLogger(__name__)


class RunnerObservation:
    def __init__(self, stores: WorkbenchStores, poll_seconds: float):
        self.stores = stores
        self.instance = uuid4()
        self.valid_seconds = max(15, math.ceil(3 * poll_seconds))
        self.next_report = 0.0
        self.writer: asyncio.Task | None = None
        self.unavailable = False

    def completed(self, *, successful: bool, engine: EnginePulse) -> None:
        now = asyncio.get_running_loop().time()
        if now < self.next_report or (self.writer and not self.writer.done()):
            return
        self.next_report = now + 5
        self.writer = asyncio.create_task(
            self._report(successful, engine), name="runner-observation"
        )

    async def _report(self, successful: bool, engine: EnginePulse) -> None:
        active = collaboration_runtime.runtime.default
        try:
            async with asyncio.timeout(2), self.stores() as repo, repo.transaction():
                await repo.record_runner_poll(
                    self.instance,
                    definition=active.definition_id if active else None,
                    version=active.version if active else None,
                    successful=successful,
                    engine=engine,
                    valid_seconds=self.valid_seconds,
                )
        except Exception:
            if not self.unavailable:
                log.warning("runner_observation_unavailable")
            self.unavailable = True
        else:
            if self.unavailable:
                log.info("runner_observation_restored")
            self.unavailable = False

    async def close(self) -> None:
        if self.writer is None:
            return
        await self.writer
        try:
            async with asyncio.timeout(2), self.stores() as repo, repo.transaction():
                await repo.forget_runner(self.instance)
        except Exception:
            # Process IDs are unique. An unremoved observation ages out by database time.
            log.warning("runner_observation_expiry_pending")


class EngineActivity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected: str
    expected_link: str
    reported: list[str]
    last_handshake: datetime | None
    rejected: int
    unidentified: int
    different_release: int
    missing_release: int


class PlatformActivity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    definition: str | None
    version: str | None
    retained: list[str]
    compatible_from: list[str]
    checked_at: datetime
    last_report: datetime | None
    polling: int
    failing: int
    other_versions: int
    stale: int
    connections: int | None
    live_leases: int
    waiting: int
    claimed: int
    needs_check: int
    oldest_seconds: int
    claim_batch: int
    engine: EngineActivity


async def snapshot(repo: WorkbenchStore) -> PlatformActivity:
    runtime = collaboration_runtime.runtime
    active = runtime.default
    definition = active.definition_id if active else None
    version = active.version if active else None
    async with asyncio.timeout(3):
        activity = await repo.platform_activity(definition, version)
    return PlatformActivity(
        definition=definition,
        version=version,
        retained=sorted(
            d.version for d in runtime.retained if d.definition_id == definition
        ),
        compatible_from=sorted(active.compatible_from) if active else [],
        claim_batch=COMMAND_BATCH,
        engine=EngineActivity(
            expected=CODEX_VERSION,
            expected_link=LINK_VERSION,
            **{
                k: activity.pop(k)
                for k in (
                    "reported",
                    "last_handshake",
                    "rejected",
                    "unidentified",
                    "different_release",
                    "missing_release",
                )
            },
        ),
        **activity,
    )
