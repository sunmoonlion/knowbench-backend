"""Claim before discovery. Publish only pages proved complete in the same scope."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityReauthRequired,
    external_account,
)
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.mcp_refresh import (
    RefreshReceipt,
    RefreshRequest,
    change_set,
    fingerprint,
)
from app.domain.workbench.mcp_services import McpService

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def refresh(
    svc: Capabilities, owner: str, asset_id: str, body: RefreshRequest
) -> RefreshReceipt:
    repo = svc.repo
    async with repo.transaction(independent=True):
        prior = await repo.refresh_receipt(
            owner, asset_id, body.operation_id, claim=body.revision
        )
        if prior:
            return prior
        asset = await repo.capability_asset(owner, asset_id, lock=True)
        if (
            asset["kind"] != "connection"
            or external_account(asset)
            or asset["status"] != "active"
        ):
            raise CapabilityError("Only available connections can be checked")
        if asset["revision"] != body.revision:
            raise StaleStateVersion("Read the current connection before checking")
        spec = await svc.library.require_service(owner, asset["detail"], lock=True)
        attempt = await repo.open_refresh(owner, asset, spec, body.operation_id)

    if attempt:
        await discover_account(svc, owner, asset, spec, attempt, resume=False)
    receipt = await repo.refresh_receipt(owner, asset_id, body.operation_id)
    if not receipt:
        raise NotFound("Refresh receipt not found")
    return receipt


async def discover_account(
    svc: Capabilities,
    owner: str,
    asset: dict[str, Any],
    spec: McpService,
    attempt: UUID,
    *,
    resume: bool,
    setup: UUID | None = None,
) -> None:
    repo = svc.repo
    revision = asset["revision"]
    asset_id = asset["id"]

    async def current():
        # A late page may close only its own job. Never replace a newer credential.
        fresh = await repo.capability_asset(owner, asset_id, lock=True)
        sync = fresh.get("mcp_sync", {})
        if (
            fresh["status"] == ("disabled" if resume else "active")
            and not fresh["detail"].get("service_unavailable")
            and fresh["revision"] == revision
            and sync.get("discovery_id") == attempt
            and sync.get("status") == "fetching"
            and sync["config_digest"] == spec.fingerprint
        ):
            return fresh
        return None

    async def stage(number, batch, cursor):
        async with repo.transaction(independent=True):
            fresh = await current()
            if not fresh:
                raise CapabilityError("Account changed during discovery")
            _, held, _ = change_set(fresh, batch, svc.operations, complete=False)
            await repo.record_refresh_page(spec, attempt, number, batch, cursor, held)

    listing = None
    generation = None
    reauth = False
    try:
        if asset["detail"]["auth"] == "oauth":
            if resume:
                provider, token = await svc.oauth.resume_account(owner, asset)
            else:
                provider, token, generation = await svc.oauth.credential(
                    owner, asset_id, revision
                )
            listing = await svc.oauth.tools(
                provider, token, asset["detail"]["oauth"]["scopes"], record_page=stage
            )
        else:
            token = await svc.library.bearer(owner, asset, resume=resume)
            if asset["detail"]["auth"] == "bearer" and not token:
                raise CapabilityReauthRequired("Use a valid credential")
            if not setup and asset["detail"].get("bearer_subject"):
                await svc.library.bearer_identity(
                    spec, token, expected=asset["detail"]["bearer_subject"]
                )
            listing = await svc.library.discover(
                owner,
                spec.url,
                token,
                record_page=stage,
                paired=asset["detail"].get("paired"),
            )
    except CapabilityReauthRequired:
        reauth = True
        if generation:
            await svc.oauth.reject(
                owner, asset_id, revision, generation, "provider_rejected_token"
            )
    except CapabilityError:
        # Failed listing, never a partial replacement or an inferred removal.
        pass

    async with repo.transaction(independent=True):
        fresh = await current()
        result = "stale"
        publication = None
        if not fresh:
            await repo.close_refresh(attempt, "stale")
        elif reauth:
            await repo.close_refresh(attempt, "incomplete")
            result = "reauth_required"
            updated = await repo.capability_update(
                owner,
                asset_id,
                revision,
                status=result,
                detail={**fresh["detail"], "reauth_reason": "account_check_failed"},
            )
            publication = updated["revision"]
        else:
            tools = (
                await repo.staged_operations(attempt) if listing is not None else None
            )
            if (
                listing is None
                or tools is None
                or fingerprint(tools) != fingerprint(listing)
            ):
                result = "incomplete"
                await repo.close_refresh(attempt, "incomplete")
            else:
                changes, held, continuity = change_set(
                    fresh, tools, svc.operations, complete=True
                )
                if setup:
                    changes = []
                    for proof in continuity.values():
                        proof["start"] = revision
                if await repo.close_refresh(
                    attempt,
                    "complete",
                    publication=revision if setup else revision + 1,
                    tools=tools,
                    changes=changes,
                    held=held,
                    continuity=continuity,
                ):
                    result = "active"
                    publication = revision if setup else revision + 1
                    detail = {
                        **fresh["detail"],
                        "tools": listing,
                        "checked_at": datetime.now(UTC).isoformat(),
                    }
                    if setup:
                        await repo.publish_setup_tools(owner, fresh, detail)
                    else:
                        await repo.capability_update(
                            owner, asset_id, revision, status="active", detail=detail
                        )
        if setup:
            status = {
                "active": "connected",
                "stale": "changed",
                "incomplete": "incomplete",
                "reauth_required": "rejected",
            }[result]
            await repo.move_setup(owner, setup, status, discovery=attempt)
        if resume:
            await repo.finish_connection_resume(attempt, result, publication)
