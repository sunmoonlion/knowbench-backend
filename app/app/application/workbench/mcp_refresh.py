"""Claim before discovery. Publish only pages proved complete in the same scope."""

from datetime import UTC, datetime

from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityReauthRequired,
    external_account,
)
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.mcp_refresh import change_set, fingerprint


async def refresh(svc, owner, asset_id, body):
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
        spec = await svc.require_service(owner, asset["detail"], lock=True)
        attempt = await repo.open_refresh(owner, asset, spec, body.operation_id)
        if not attempt:
            return await repo.refresh_receipt(owner, asset_id, body.operation_id)

    async def current():
        # A late page may close only its own job. Never replace a newer credential.
        fresh = await repo.capability_asset(owner, asset_id, lock=True)
        sync = fresh.get("mcp_sync", {})
        if (
            fresh["status"] == "active"
            and fresh["revision"] == body.revision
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
    sealed = None
    try:
        if asset["detail"]["auth"] == "oauth":
            provider, token, sealed = await svc.oauth.credential(
                owner, asset_id, body.revision
            )
            listing = await svc.oauth.tools(
                provider, token, asset["detail"]["oauth"]["scopes"], record_page=stage
            )
        else:
            listing = await svc._discover(
                owner, spec.url, svc.secret(asset), record_page=stage
            )
    except CapabilityReauthRequired:
        if sealed:
            await svc.oauth.reject(
                owner, asset_id, body.revision, sealed, "provider_rejected_token"
            )
    except CapabilityError:
        # Failed listing, never a partial replacement or an inferred removal.
        pass

    async with repo.transaction(independent=True):
        fresh = await current()
        if not fresh:
            await repo.close_refresh(attempt, "stale")
        else:
            tools = (
                await repo.staged_operations(attempt) if listing is not None else None
            )
            if (
                listing is None
                or tools is None
                or fingerprint(tools) != fingerprint(listing)
            ):
                await repo.close_refresh(attempt, "incomplete")
            else:
                changes, held, continuity = change_set(
                    fresh, tools, svc.operations, complete=True
                )
                if await repo.close_refresh(
                    attempt,
                    "complete",
                    publication=body.revision + 1,
                    tools=tools,
                    changes=changes,
                    held=held,
                    continuity=continuity,
                ):
                    await repo.capability_update(
                        owner,
                        asset_id,
                        body.revision,
                        status="active",
                        detail={
                            **fresh["detail"],
                            "tools": listing,
                            "checked_at": datetime.now(UTC).isoformat(),
                        },
                        secret=fresh["secret"],
                    )
        return await repo.refresh_receipt(owner, asset_id, body.operation_id)
