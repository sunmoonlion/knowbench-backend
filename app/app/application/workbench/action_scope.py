"""Lock the original task and session in a single order."""

from __future__ import annotations

from typing import Any

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import (
    CapabilityError,
)


class ActionScope:
    def __init__(self, repo: WorkbenchStore) -> None:
        self.repo = repo

    async def conversation(self, owner: str, session_id: str) -> dict[str, Any]:
        """Ordinary mutation order: session, then selection, then assets/calls.

        Task-owned paths retain their existing Task locking discipline. A wheel
        change while this lock was awaited must not switch into that lock order.
        """
        session = await self.repo.get_session(
            session_id, owner_actor_id=owner, for_update=True
        )
        if session["wheel"] != "user" or session.get("active_task_id"):
            raise CapabilityError(
                "Conversation execution changed; reload its capability scope"
            )
        return session

    async def lock_turn(self, owner: str, session_id: str) -> dict[str, Any]:
        """Task (when present) precedes Session, then capability rows.

        Recheck the wheel after waiting: a stale session read cannot cause a
        second Task lock below an already-held Session or Selection lock.
        """
        before = await self.repo.get_session(session_id, owner_actor_id=owner)
        task_id = before.get("active_task_id")
        if task_id:
            await self.repo.get_task(
                str(task_id), owner_actor_id=owner, for_update=True
            )
        session = await self.repo.get_session(
            session_id, owner_actor_id=owner, for_update=True
        )
        if (
            str(session.get("active_task_id")) != str(task_id)
            or session["wheel"] != before["wheel"]
        ):
            raise CapabilityError(
                "Execution ownership changed while locking its capability scope"
            )
        return session

    async def lock_call(self, owner: str, call: dict[str, Any]) -> dict[str, Any]:
        if call["detail"].get("program_turn") and call.get("task_id"):
            await self.repo.lock_program_task(owner, call)
        elif call.get("task_id"):
            await self.repo.get_task(
                str(call["task_id"]), owner_actor_id=owner, for_update=True
            )
        return await self.repo.get_session(
            call["session_id"], owner_actor_id=owner, for_update=True
        )
