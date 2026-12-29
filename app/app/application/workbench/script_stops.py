"""Persist one stop intent. A stop signal preserves the Job for receipt collection."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.execution_receipts import check_target

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


def _pending(result: dict[str, Any] | None = None) -> dict[str, Any]:
    return {**(result or {"message": "Stop requested"}), "stop_requested": True}


def stop_marker(detail: dict[str, Any]) -> dict[str, bool]:
    return (
        {"stop_requested": True}
        if (detail.get("result") or {}).get("stop_requested") is True
        else {}
    )


def merge_skill_stop(
    claim: dict[str, Any], original_digest: str, receipt: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Accept only a pending stop added during handoff or receipt polling."""
    marker = stop_marker(claim)
    if not marker:
        return claim, receipt
    if claim["result"] == _pending() and digest(claim) != original_digest:
        # The caller still compares every other field against the original digest.
        claim = {k: v for k, v in claim.items() if k != "result"}
    return claim, {**receipt, "result": {**receipt["result"], **marker}}


async def request_stop(
    svc: Capabilities, owner: str, call: dict[str, Any], *, observed: bool = False
) -> None:
    """Persist before signalling. Only the collector may retry a missing acknowledgement."""
    from app.application.workbench import script_preparation
    from app.application.workbench.commission_control import close_unsent_call

    async with svc.repo.transaction():
        await svc._locked_call_session(owner, call)
        current = await svc.repo.capability_call(owner, call["id"], lock=True)
        if not observed and script_preparation.waiting(current):
            await close_unsent_call(svc.repo, owner, current)
            return
        status = current["status"]
        detail = current["detail"]
        metered = detail.get("execution_kind") in ("formal_script", "registry_script")
        if status != "dispatching" and not (
            metered and observed and status in ("unknown", "failed")
        ):
            return
        if (
            metered
            and observed
            and "consume" in await svc.repo.script_budget_entries(call["id"])
        ):
            return
        if not stop_marker(detail):
            await svc.repo.update_call(
                owner,
                call["id"],
                status,
                {**detail, "result": _pending(detail.get("result"))},
            )
        elif not observed:
            return
    await signal_stop(svc, owner, current, observed=observed)


async def signal_stop(
    svc: Capabilities, owner: str, call: dict[str, Any], *, observed: bool = False
) -> None:
    if svc.script_executor is not None:
        try:
            check_target(svc.script_executor.target, call["detail"])
            await svc.script_executor.request_stop(owner, call["id"])
        except (OSError, WorkbenchError, ValueError):
            if observed:
                raise
        except Exception as exc:
            # The persisted stop must survive a broken worker. Never expose payloads.
            logging.getLogger(__name__).error(
                "Script stop fault (%s)", type(exc).__name__
            )
            if observed:
                raise
