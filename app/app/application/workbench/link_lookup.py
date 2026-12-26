"""One approved lookup on a paired device, with independent step decisions."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from uuid import UUID

from app.application.workbench.agent_service import AgentService
from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityOutcomeUnknown,
    digest,
)
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.link_operations import (
    RECEIPT,
    Begin,
    Decision,
    LocalKey,
    LocalPage,
    LocalReceipt,
    RecordedAction,
)

TERMINAL = {"unknown", "completed", "stopped"}


def verify_receipt(request: RecordedAction, receipt: LocalReceipt) -> None:
    if (
        any(getattr(receipt, k) != getattr(request, k) for k in LocalKey.model_fields)
        or receipt.events[0].proof != request.task_digest
    ):
        raise CapabilityOutcomeUnknown("Link receipt is for another action")
    browser = isinstance(request.task.target, LocalPage)
    steps = [event.stage for event in receipt.events]
    if (
        (len(steps) > 1 and browser != (steps[1] == "launch_sent"))
        or (receipt.pending == "launch" and not browser)
        or (
            receipt.status == "completed"
            and (
                not receipt.value
                or receipt.events[-1].proof
                != digest(
                    [
                        receipt.events[-2].proof,
                        "verified",
                        receipt.model_dump()["value"],
                    ]
                )
            )
        )
    ):
        raise CapabilityOutcomeUnknown("Unexpected local steps")
    if receipt.value:
        try:
            request.task.form.check_value(receipt.value)
        except CapabilityError as exc:
            raise CapabilityOutcomeUnknown("Unexpected local result format") from exc


async def recover(service: AgentService, request: RecordedAction) -> LocalReceipt:
    """Read by the old binding. No creation, decision or new dispatch."""
    try:
        key = LocalKey.for_task(
            UUID(request.action_id), request.device_id, request.generation, request.task
        )
        raw = await service.call(
            request.task.relay_user, RECEIPT, key.model_dump(), wait_seconds=5
        )
        receipt = LocalReceipt.model_validate(raw)
        verify_receipt(request, receipt)
        return receipt
    except (WorkbenchError, ValueError, OSError) as exc:
        raise CapabilityOutcomeUnknown("Inspect the original device receipt") from exc


class LocalReview:
    def __init__(
        self,
        request: Begin,
        authorize: Callable[[], Awaitable[str]],
        observe: Callable[[LocalReceipt], Awaitable[None]],
    ) -> None:
        self.request = request
        self.authorize = authorize
        self.observe = observe
        self.previous: LocalReceipt | None = None
        self.challenges: set[str] = set()
        self.allowed: set[str] = set()
        self.held = False
        self.stopping = False

    async def __call__(self, receipt: LocalReceipt) -> Decision | None:
        verify_receipt(self.request, receipt)
        last = self.previous
        if last and (
            last.status in TERMINAL
            or receipt.revision < last.revision
            or (receipt.revision == last.revision and receipt != last)
            or receipt.events[: len(last.events)] != last.events
        ):
            raise CapabilityOutcomeUnknown("Out-of-order Link receipt")
        sent = {
            e.stage.removesuffix("_sent")
            for e in receipt.events
            if e.stage.endswith("_sent")
        }
        if not sent.issubset(self.allowed):
            raise CapabilityOutcomeUnknown("Local send not authorized on this stream")
        if receipt != last:
            await self.observe(receipt)
        self.previous = receipt
        if receipt.status in TERMINAL:
            return None
        if receipt == last:
            await asyncio.sleep(0.25)
        directive = "poll"
        challenge = None
        if not self.stopping:
            try:
                control = await self.authorize()
            except CapabilityError:
                control = "revoke"
            if time.time() >= self.request.task.expires or control not in (
                "run",
                "pause",
                "stop",
                "revoke",
            ):
                control = "revoke"
            if control in ("stop", "revoke"):
                directive = control
                self.stopping = True
            elif control == "pause":
                if not self.held:
                    directive = "pause"
                self.held = True
            elif self.held:
                directive = "resume"
                self.held = False
            elif receipt.status == "waiting":
                challenge = receipt.challenge
                step = receipt.pending
                if (
                    not challenge
                    or not step
                    or challenge in self.challenges
                    or step in sent
                ):
                    raise CapabilityOutcomeUnknown("Duplicate local action request")
                self.challenges.add(challenge)
                self.allowed.add(step)
                directive = "allow"
        return Decision.model_validate(
            {
                **{k: getattr(receipt, k) for k in LocalKey.model_fields},
                "directive": directive,
                "revision": receipt.revision,
                "challenge": challenge,
            }
        )
