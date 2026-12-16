"""按原运行授权号交还已结束委托。仅来源确认后标记交还。

未明的交还沿用同一运行号幂等核实。来源明确拒绝无效编号时单独记录，停止自动重试。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from app.application.ports.workbench import WorkbenchStores

log = logging.getLogger(__name__)


class GrantReleaser:
    def __init__(
        self,
        stores: WorkbenchStores,
        release: Callable[[str], Awaitable[None]],
        *,
        interval_seconds: float = 30.0,
    ) -> None:
        self.stores = stores
        # 按 ref 交还：knowbase 的 release_run(ref)
        self.release = release
        self.interval_seconds = interval_seconds

    async def sweep(self) -> int:
        async with self.stores() as repo:
            found = await repo.runs_to_release()
        released = 0
        for run in found:
            task, ref = run["task_id"], run["grant_ref"]
            async with self.stores() as repo, repo.transaction():
                generation = await repo.claim_run_release(task, ref)
            if generation is None:
                continue
            try:
                await self.release(ref)
                outcome = "released"
            except Exception as exc:
                outcome = (
                    "ref_invalid"
                    if getattr(exc, "code", None) == "ref_invalid"
                    else "unknown"
                )
                log.warning(
                    "grant release unresolved task=%s outcome=%s", task, outcome
                )
            async with self.stores() as repo, repo.transaction():
                if await repo.finish_run_release(task, ref, generation, outcome):
                    released += 1
        return released

    async def run_forever(self, stop: asyncio.Event) -> None:
        log.info("grant release starting interval=%ss", self.interval_seconds)
        while not stop.is_set():
            try:
                await self.sweep()
            except Exception:  # noqa: BLE001 — 这条线不能因为一次出错就停
                log.exception("grant release sweep failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.interval_seconds)
            except TimeoutError:
                pass
