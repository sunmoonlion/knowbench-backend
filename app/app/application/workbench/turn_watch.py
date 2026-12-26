"""Observe one accepted expert turn, preserving its identity and late usage on stop."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.application.ports.workbench import AppServerConnection
from app.application.workbench.method_tools import bind_turn
from app.domain.workbench.compute_progress import MISSING_TASK_MESSAGE
from app.domain.workbench.errors import WorkbenchError

if TYPE_CHECKING:
    from app.application.workbench.runner import SandboxLink

log = logging.getLogger(__name__)

# Permission revocation takes priority over all of these, including when
# a guard fires while we await the authority check.
_GUARDS = (
    ("probe", "tool"),
    ("planning", "planning"),
    ("lookup", "lookup"),
    ("compute", "tool"),
    ("idle", "idle"),
)
_PREFIX = {
    "planning": "data_planning",
    "lookup": "expert_lookup",
    "tool": "tool_execution",
    "idle": "step_progress",
    "permission": "method_permission",
}


@dataclass(slots=True)
class TurnWatch:
    link: SandboxLink
    client: AppServerConnection
    thread_id: str
    turn_id: str
    waiter: dict[str, Any]
    _interrupt_sent: bool = field(default=False, init=False)
    _waiting: bool = field(default=False, init=False)

    async def _interrupt(self) -> bool:
        if self._interrupt_sent:
            return False
        # Set the flag before I/O. Even a lost reply must not trigger a second send.
        self._interrupt_sent = True
        try:
            await self.client.request(
                "turn/interrupt",
                {"threadId": self.thread_id, "turnId": self.turn_id},
                timeout=30,
            )
        except (OSError, RuntimeError, ValueError, WorkbenchError) as exc:
            log.warning("Method interrupt unconfirmed (%s)", type(exc).__name__)
            return False
        return True

    async def _bind(self, attempt: tuple[str, str], tools: list[str] | None) -> None:
        try:
            async with self.link.runner.stores() as repo:
                bound = await bind_turn(
                    repo, attempt, self.thread_id, self.turn_id, execution_tools=tools
                )
        except Exception as exc:
            # Already accepted by the server. A storage fault must not leave
            # native approvals blocked on a future or discard the original usage.
            log.error("Method turn binding unavailable (%s)", type(exc).__name__)
            bound = False
        self.waiter["attempt_bound"].set_result(bound)
        if not bound:
            self.waiter["error"] = "execution changed before turn binding"
            await self._interrupt()

    async def _late_usage(self) -> None:
        for _ in range(20):
            if self.waiter["reported"]:
                break
            await asyncio.sleep(0.1)

    async def _stop(self, stage: str, reason: str) -> None:
        waiter = self.waiter
        future = waiter["future"]
        confirmed = future.done()
        if not confirmed and await self._interrupt():
            try:
                await asyncio.wait_for(asyncio.shield(future), 5)
                confirmed = True
            except (OSError, RuntimeError, ValueError, WorkbenchError):
                confirmed = False
        if not confirmed:
            # Even when the channel rejects the interrupt, a matching idle
            # thread can verify that the old turn has stopped.
            try:
                confirmed = (
                    await self.link.turn_running(self.thread_id, self.turn_id) is False
                )
            except (OSError, RuntimeError, ValueError, WorkbenchError):
                confirmed = False
        waiter["error"] = f"{_PREFIX[stage]}_{reason}"
        if confirmed:
            waiter[f"{stage}_failure"] = reason
            await self._late_usage()
        else:
            waiter[f"{stage}_stop_unconfirmed"] = True
            waiter["error"] += ": stop not confirmed; execution requires recovery"

    def _failed_guard(self) -> tuple[str, str, str] | None:
        for name, stage in _GUARDS:
            guard = self.waiter[name + "_guard"]
            if guard and guard.failure:
                return name, stage, guard.failure
        return None

    async def _check_permissions(self, attempt: tuple[str, str]) -> bool:
        waiting, revoked = await self.link.method_capability_state(attempt)
        if revoked:
            await self._stop("permission", "revoked")
            return False
        if waiting != self._waiting:
            if waiting:
                self.link._wait_started(self.thread_id)
            else:
                self.link._wait_ended(self.thread_id)
            self._waiting = waiting
        return True

    async def _observe(self, attempt: tuple[str, str] | None, deadline: float) -> None:
        link, waiter, thread = self.link, self.waiter, self.thread_id
        loop = asyncio.get_running_loop()
        interval = (
            0.25
            if any(
                waiter[k + "_guard"] for k in ("probe", "planning", "lookup", "compute")
            )
            else 5.0
        )
        while not waiter["future"].done():
            if attempt and link.capability_scopes.get(thread):
                if not await self._check_permissions(attempt):
                    return
            if guard := waiter["idle_guard"]:
                now = loop.time() - link.waited(thread)
                guard.tick(now)
                await link._notice_stall(waiter, guard, now)
            if self._failed_guard():
                break
            # Time waiting for the owner to answer does not exhaust this step.
            left = deadline + link.waited(thread) - loop.time()
            if left <= 0:
                raise TimeoutError
            try:
                await asyncio.wait_for(
                    asyncio.shield(waiter["future"]), min(left, interval)
                )
                break
            except TimeoutError:
                continue
        if failure := self._failed_guard():
            name, stage, reason = failure
            await self._stop(stage, reason)
            if name == "probe":
                waiter["error"] = reason
            elif name == "compute" and waiter["tool_failure"]:
                waiter["error"] = MISSING_TASK_MESSAGE

    async def _timeout(self, lookup: bool) -> None:
        waiter = self.waiter
        waiter["timed_out"] = True
        if waiter["probe_guard"]:
            await self._stop("tool", "time_limit")
        elif waiter["planning_guard"] or lookup:
            await self._stop(
                "planning" if waiter["planning_guard"] else "lookup", "time_limit"
            )
        elif waiter["idle_guard"]:
            await self._stop("idle", "time_limit")
        else:
            waiter["error"] = "turn timed out"
            await self._interrupt()

    async def wait(
        self,
        attempt: tuple[str, str] | None,
        tools: list[str] | None,
        *,
        within: float | None,
        lookup: bool,
    ) -> None:
        deadline = (
            asyncio.get_running_loop().time()
            - self.link.waited(self.thread_id)
            + (within if within is not None else float("inf"))
        )
        try:
            if attempt is not None:
                await self._bind(attempt, tools)
            await self._observe(attempt, deadline)
            await self._late_usage()
        except TimeoutError:
            await self._timeout(lookup)
        except ConnectionError as exc:
            self.waiter["error"] = f"connection lost: {exc}"
        finally:
            if self._waiting:
                self.link._wait_ended(self.thread_id)
            self.link._forget_turn(self.thread_id, self.turn_id)
