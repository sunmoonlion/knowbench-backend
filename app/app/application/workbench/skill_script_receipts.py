"""Collect one unmetered Skill Job. Only terminal evidence permits destructive cleanup."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.application.workbench.method_capabilities import check_runtime_method
from app.application.workbench.script_poll import poll
from app.application.workbench.script_stops import request_stop, stop_marker
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.execution_receipts import check_target, execution_key

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def _authorized(svc: Capabilities, call: dict[str, Any]) -> bool:
    owner, intent = call["owner_actor_id"], call["detail"]
    async with svc.repo.transaction():
        selected = await svc.repo.capability_selection(owner, call["session_id"])
        asset = await svc.repo.capability_asset(owner, call["source_asset_id"])
        runtime = selected["runtime"]
        valid = (
            asset["status"] == "active"
            and asset["revision"] == intent["revision"]
            and runtime.get("token_hash") == intent["runtime"]
            and selected["revision"] == intent["selection_revision"]
            and not runtime.get("aborted")
            and datetime.fromisoformat(
                runtime.get("expires_at", "1970-01-01T00:00:00+00:00")
            )
            > datetime.now(UTC)
        )
        if valid and intent.get("method"):
            session = await svc.repo.get_session(
                call["session_id"], owner_actor_id=owner
            )
            try:
                await check_runtime_method(
                    svc.repo,
                    owner,
                    session,
                    runtime,
                    resource_delegations=svc.resource_delegations,
                )
            except CapabilityError:
                valid = False
    return valid


async def _collect(svc: Capabilities, call: dict[str, Any]) -> None:
    owner, cid, intent = call["owner_actor_id"], call["id"], call["detail"]
    executor = svc.script_executor
    if executor is None:
        raise CapabilityError("Cannot observe the original script execution")
    check_target(executor.target, intent)
    elapsed = datetime.now(UTC) - call["updated_at"]
    stopping = bool(stop_marker(intent)) or elapsed > timedelta(minutes=2)
    try:
        receipt = (await executor.status(owner, cid)).for_run(
            cid, execution_key(intent)
        )
    except Exception:
        # Lost observation must not prevent revocation from reaching the worker.
        if stopping or not await _authorized(svc, call):
            await request_stop(svc, owner, call, observed=True)
        raise
    state = receipt.state
    if state == "finished":
        result = dict(receipt.result or {})
        result["isError"] = result["exit_code"] != 0 or result["timed_out"]
        status = "failed" if result["isError"] else "succeeded"
    elif state == "failed":
        status, result = "failed", {"isError": True, "message": receipt.error}
    elif state == "absent" and elapsed > timedelta(seconds=30):
        status, result = (
            "unknown",
            {
                "isError": True,
                "message": "Script receipt is unavailable; execution was not retried",
            },
        )
    else:
        if state == "running" and (stopping or not await _authorized(svc, call)):
            await request_stop(svc, owner, call, observed=True)
        await svc.repo.record_call_poll(call)
        return

    saved = await svc.delivery.finish_dispatch(
        owner, call, digest(intent), {**intent, "result": result}, status
    )
    if state in ("finished", "failed") and saved["status"] in ("succeeded", "failed"):
        # A terminal receipt is durable. Job TTL handles an unavailable cleanup service.
        await executor.cancel(owner, cid)


async def reconcile(svc: Capabilities) -> None:
    for call in await svc.repo.capability_pending_scripts():
        await poll(svc.repo, call, _collect(svc, call), metered=False)
