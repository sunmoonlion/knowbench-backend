"""Prepare an unmetered Skill container and deliver the approved inputs once."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.application.ports.capability_services import (
    ScriptExecutor,
)
from app.domain.workbench.capabilities import (
    CapabilityError,
)
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.execution_receipts import check_target

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities

log = logging.getLogger(__name__)


async def start(
    svc: Capabilities,
    owner: str,
    call: dict[str, Any],
    intent: dict[str, Any],
    script_input: dict[str, Any],
) -> None:
    from app.application.workbench.script_inputs import resolve_inputs
    from app.domain.workbench.script_io import input_manifest

    executor = svc.script_executor
    if executor is None:
        raise CapabilityError("Script execution is unavailable")
    check_target(executor.target, intent)
    call_id = call["id"]
    await svc.delivery.initial_send(owner, call, intent)
    try:
        inputs = await resolve_inputs(svc.repo, owner, call, svc.script_material_source)
    except WorkbenchError:
        raise
    except (OSError, ValueError) as exc:
        raise CapabilityError("Authorized script inputs could not be read") from exc
    script_input["inputs"] = inputs
    try:
        check_target(executor.target, intent)
        await executor.prepare(owner, call_id, script_input)
        await svc.delivery.check_before_send(owner, call, intent)
        if inputs:
            # A slow image pull must not extend a revoked material grant.
            live = await resolve_inputs(
                svc.repo, owner, call, svc.script_material_source, recheck=True
            )
            if live != inputs:
                raise CapabilityError(
                    "Approved script inputs changed while preparing the container"
                )
            async with svc.repo.transaction():
                await svc.delivery.check_before_send(owner, call, intent)
                await svc.repo.append_event(
                    session_id=call["session_id"],
                    task_id=call.get("task_id"),
                    attempt_id=call.get("attempt_id"),
                    kind="tool",
                    event_type="capability/script_inputs_prepared",
                    payload={
                        "call_id": call_id,
                        "subject_digest": call["digest"],
                        "files": input_manifest(inputs),
                    },
                )
        check_target(executor.target, intent)
    except (WorkbenchError, OSError, ValueError) as exc:
        await _release_empty(executor, owner, call_id, intent)
        if isinstance(exc, WorkbenchError):
            raise
        raise CapabilityError(
            "Script input was not delivered to the reserved container"
        ) from exc
    from app.domain.workbench.capabilities import ScriptInputNotSent

    try:
        await executor.start(owner, call_id, script_input)
    except ScriptInputNotSent:
        await _release_empty(executor, owner, call_id, intent)
        raise
    except Exception as exc:
        # The worker may already have the bytes. Collect this Job by call ID only.
        await svc.repo.record_call_poll(
            call, "input_unconfirmed:" + type(exc).__name__[:80]
        )


async def _release_empty(
    executor: ScriptExecutor, owner: str, call_id: str, intent: dict[str, Any]
) -> None:
    """Only before delivery. A lost cancellation still leaves the worker deadline and TTL."""
    try:
        check_target(executor.target, intent)
        await executor.cancel(owner, call_id)
    except (OSError, WorkbenchError, ValueError) as exc:
        log.warning(
            "Empty script reservation cleanup unavailable (%s)", type(exc).__name__
        )
