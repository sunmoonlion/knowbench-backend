"""Current connection and permission checks for both default columns."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.domain.workbench.capabilities import CapabilityError, digest, external_account
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.operation_defaults import (
    DefaultChange,
    DefaultReceipt,
    OperationDefaults,
    present,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def inspect(
    svc: Capabilities, owner: str, asset_id: UUID, *, lock: bool = False
) -> tuple[OperationDefaults, dict[str, Any], dict[str, dict[str, Any]]]:
    asset = await svc.repo.capability_asset(owner, str(asset_id), lock=lock)
    if asset["kind"] != "connection" or external_account(asset):
        raise NotFound("Connection not found")
    records = await svc.repo.connection_defaults(owner)
    view, entries = present(svc.operations, asset, records)
    return view, asset, entries


async def save(
    svc: Capabilities, owner: str, asset_id: UUID, body: DefaultChange
) -> DefaultReceipt:
    fingerprint = digest([str(asset_id), body.model_dump(mode="json")])
    async with svc.repo.transaction():
        prior = await svc.repo.lock_default_request(
            owner, body.operation_id, fingerprint
        )
        if prior:
            return DefaultReceipt(
                **{k: prior[k] for k in ("connection_id", "revision", "operation_id")}
            )
        view, asset, entries = await inspect(svc, owner, asset_id, lock=True)
        if (view.revision, view.asset_revision, view.basis) != (
            body.revision,
            body.asset_revision,
            body.basis,
        ):
            raise StaleStateVersion("Review the current connection and choices again")
        choices = {}
        for mode in ("chat", "work"):
            selected = getattr(body, mode)
            if len(selected) > getattr(view, mode).remaining:
                raise StaleStateVersion("Review the remaining operation limit")
            if any(not entries.get(key, {}).get("pin") for key in selected):
                raise CapabilityError(
                    "Review the available operations for this connection"
                )
            choices[mode] = [entries[key] for key in selected]
        saved = await svc.repo.save_connection_defaults(
            owner,
            asset,
            view.revision + 1,
            "saved",
            choices,
            request=body,
            fingerprint=fingerprint,
        )
        return DefaultReceipt(**saved)
