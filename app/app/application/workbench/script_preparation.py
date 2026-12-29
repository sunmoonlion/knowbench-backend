"""Reserve one metered script slot. Only the original prepare reply can defer it."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from jsonschema.exceptions import ValidationError as JsonSchemaValidationError

from app.application.workbench import script_stops
from app.application.workbench.script_budget import settle
from app.domain.workbench.capabilities import (
    ScriptInputUnconfirmed,
    ScriptNotProvisioned,
    digest,
)
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.execution_receipts import check_target

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


log = logging.getLogger(__name__)

OCCUPIED = "slot_occupied_before_creation"


def waiting(call: dict[str, Any]) -> bool:
    return (
        call["status"] == "pending_dispatch"
        and call.get("receipt_problem") == OCCUPIED
        and call["detail"].get("execution_kind") in ("registry_script", "formal_script")
    )


def deferred(call: dict[str, Any]) -> bool:
    retry_at = call.get("receipt_retry_at")
    return waiting(call) and retry_at is not None and retry_at > datetime.now(UTC)


async def launch(
    svc: Capabilities,
    owner: str,
    call: dict[str, Any],
    *,
    build: Callable[[], Awaitable[dict[str, Any]]],
    recheck: Callable[[], Awaitable[None]],
    uncertain: Callable[[], Awaitable[None]],
) -> None:
    """A committed claim may cross the billable boundary just once."""
    from app.application.workbench.approved_dispatch import DeferredBeforeSend

    executor = svc.script_executor
    if executor is None:
        await _unstarted(svc, owner, call)
        return
    try:
        check_target(executor.target, call["detail"])
        payload = await build()
    except DeferredBeforeSend:
        raise
    except (WorkbenchError, ValueError, JsonSchemaValidationError):
        await _unstarted(svc, owner, call)
        return
    except Exception as exc:
        # Even an internal fault here precedes the first reservation request.
        log.error("Script input assembly fault (%s)", type(exc).__name__)
        await _unstarted(svc, owner, call)
        return

    try:
        try:
            await executor.prepare(owner, call["id"], payload)
        except ScriptNotProvisioned as exc:
            # Only the prepare exchange itself can prove that no Job exists.
            await _unstarted(svc, owner, call, exc.stage)
            return
        await recheck()
        check_target(executor.target, call["detail"])
        try:
            await executor.start(owner, call["id"], payload)
        except ScriptInputUnconfirmed:
            await svc.repo.record_call_poll(call, "input_unconfirmed")
    except WorkbenchError:
        await script_stops.request_stop(svc, owner, call)
    except (OSError, ValueError):
        await uncertain()
    except Exception as exc:
        # Preserve the hold even on unexpected adapter or storage failures.
        log.error(
            "Script dispatch fault after reservation request (%s)", type(exc).__name__
        )
        await uncertain()


async def _unstarted(
    svc: Capabilities,
    owner: str,
    call: dict[str, Any],
    stage: str = "before_provisioning",
) -> None:
    """Keep a verified wait on the same attempt. A concurrent stop takes precedence."""
    from app.application.workbench.approved_dispatch import record_dispatch

    repo, cid = svc.repo, call["id"]
    async with repo.transaction(independent=True):
        await svc.scope.lock_call(owner, call)
        current = await repo.capability_call(owner, cid, lock=True)
        if (
            stage == OCCUPIED
            and current["status"] == "dispatching"
            and current["digest"] == call["digest"]
            and current["detail"] == call["detail"]
            and current["detail"].get("result") is None
        ):
            task = await repo.get_task(str(current["task_id"]), owner_actor_id=owner)
            if not task.get("cancel_requested_at") and str(
                task["active_attempt_id"]
            ) == str(current["attempt_id"]):
                # Pending approvals already have a five-second recovery interval.
                # Recovery revalidates the original authorization and reservation.
                queued = await record_dispatch(repo, owner, current, "pending_dispatch")
                await repo.record_call_poll(queued, OCCUPIED, 5)
                return
        await settle(
            repo,
            owner,
            cid,
            amount=Decimal("0"),
            evidence={"run_id": cid, "stage": stage},
        )
        if current["status"] != "dispatching":
            return
        detail = current["detail"]
        result = {
            **script_stops.stop_marker(detail),
            "isError": True,
            "message": "Script did not start",
        }
        await svc.delivery.finish_dispatch(
            owner, current, digest(detail), {**detail, "result": result}, "failed"
        )
