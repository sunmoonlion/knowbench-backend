"""按原运行授权号交还已结束委托。仅来源确认后标记交还。

未明的交还沿用同一运行号幂等核实。来源明确拒绝无效编号时单独记录，停止自动重试。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from app.application.ports.workbench import WorkbenchStores

log = logging.getLogger(__name__)


class GrantReleaser:
    def __init__(
        self,
        stores: WorkbenchStores,
        release: Callable[[str], Awaitable[None]],
    ) -> None:
        self.stores = stores
        # 按 ref 交还：knowbase 的 release_run(ref)
        self.release = release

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
