"""Connection management is separate from Skill installation and call approval."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.application.workbench.mcp_refresh import discover_account
from app.domain.workbench.capabilities import (
    CapabilityError,
    digest,
    external_account,
    tool_key,
)
from app.domain.workbench.connection_changes import (
    Change,
    ConnectionChange,
    ConnectionPreview,
    ConnectionReceipt,
    Impact,
)
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.mcp_refresh import AffectedSession

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def preview(
    svc: Capabilities,
    owner: str,
    connection: str,
    action: Change,
    *,
    lock: bool = False,
) -> tuple[ConnectionPreview, dict[str, Any]]:
    repo = svc.repo
    asset = await repo.capability_asset(owner, connection, lock=lock)
    if asset["kind"] != "connection":
        raise NotFound("Connection not found")
    detail = asset["detail"]
    sync = asset.get("mcp_sync", {})
    if asset["status"] == "disconnected" or (
        action != "disconnect"
        and (
            detail.get("service_unavailable")
            or external_account(asset)
            or asset["status"] != ("active" if action == "pause" else "disabled")
        )
    ):
        raise CapabilityError("Review the current connection before changing it")
    if action == "resume" and sync.get("status") in ("fetching", "unknown"):
        raise CapabilityError("Look up the original recovery")
    names = {t["name"] for t in detail.get("tools", [])} | set(sync.get("held", []))
    sessions = await repo.connected_sessions(
        owner, connection, {tool_key(connection, n): n for n in names}
    )
    saved = (await repo.connection_defaults(owner)).get(connection, {})
    choices = saved.get("choices", {})
    calls = await repo.current_connection_calls(owner, connection)
    impact = Impact(
        chat=len(choices.get("chat", [])),
        work=len(choices.get("work", [])),
        sessions=sum(s["task_id"] is None for s in sessions),
        tasks=sum(s["task_id"] is not None for s in sessions),
        approvals=sum(c["status"] == "awaiting_approval" for c in calls),
        in_flight=sum(c["status"] == "dispatching" for c in calls),
        unknown=sum(c["status"] == "unknown" for c in calls),
        read_grants=sum(bool(c["granted"]) for c in calls),
        listing=sync.get("status") in ("fetching", "unknown"),
    )
    result = ConnectionPreview(
        connection_id=UUID(connection),
        revision=asset["revision"],
        action=action,
        impact=impact,
        affected=[AffectedSession.model_validate(item) for item in sessions],
        basis="",
    )
    result.basis = digest(
        [
            str(owner),
            result.model_dump(mode="json"),
            asset["status"],
            calls,
            saved.get("revision"),
            str(sync.get("discovery_id")),
            sync.get("status"),
            sync.get("held"),
        ]
    )
    return result, asset


async def change(
    svc: Capabilities, owner: str, connection: str, body: ConnectionChange
) -> ConnectionReceipt:
    repo = svc.repo
    proof = digest([connection, body.model_dump(mode="json")])
    async with repo.transaction(independent=True):
        prior = await repo.mcp_connection_receipt(
            owner, connection, body.operation_id, claim=proof
        )
        if prior:
            return prior
        checked, asset = await preview(svc, owner, connection, body.action, lock=True)
        if checked.basis != body.basis or checked.revision != body.revision:
            raise StaleStateVersion("The impact changed. Review it again.")
        detail = dict(asset["detail"])
        oauth = detail["auth"] == "oauth"
        external = "none"
        if body.action == "resume":
            spec = await svc.library.require_service(owner, detail, lock=True)
            attempt = await repo.open_refresh(owner, asset, spec, None)
            if attempt is None:
                raise StaleStateVersion("Check the current discovery before resuming")
            await repo.record_connection_change(
                owner, checked, body.operation_id, proof, "checking", discovery=attempt
            )
        else:
            status = "disabled"
            credentials = (
                await svc.oauth.maintenance_credentials(owner, asset) if oauth else None
            )
            if body.action == "disconnect":
                status = "disconnected"
                if oauth:
                    external = "unconfirmed"
                    detail["revocation"] = (
                        "local_access_removed; external_revocation_unconfirmed"
                    )
                elif detail["auth"] == "bearer":
                    external = "self"
                    detail["revocation"] = (
                        "local_access_removed; revoke bearer credential at provider if required"
                    )
            elif oauth and (not credentials or "refresh_started" in credentials):
                status = "reauth_required"
                detail["reauth_reason"] = "refresh_interrupted"
            saved = await repo.capability_update(
                owner,
                connection,
                body.revision,
                status=status,
                detail=detail,
            )
            await repo.record_connection_change(
                owner,
                checked,
                body.operation_id,
                proof,
                status,
                publication=saved["revision"],
                external=external,
            )

    if body.action == "resume":
        await discover_account(svc, owner, asset, spec, attempt, resume=True)
    elif (
        body.action == "disconnect"
        and oauth
        and await svc.oauth.revoke_disconnected(asset, credentials)
    ):
        async with repo.transaction(independent=True):
            updated = await repo.capability_update(
                owner,
                connection,
                saved["revision"],
                status="disconnected",
                detail={**detail, "revocation": "provider_revoked"},
            )
            await repo.confirm_connection_revocation(
                owner, body.operation_id, updated["revision"]
            )
    receipt = await repo.mcp_connection_receipt(owner, connection, body.operation_id)
    if not receipt:
        raise NotFound("Change receipt not found")
    return receipt
