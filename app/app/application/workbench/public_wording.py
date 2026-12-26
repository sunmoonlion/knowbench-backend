"""Public catalog maintenance under one approved platform allowance."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid5

from app.application.ports.workbench import WorkbenchStore, WorkbenchStores
from app.application.workbench.bounded_turns import enqueue
from app.application.workbench.operation_labels import reference
from app.application.workbench.public_operations import complete_public
from app.application.workbench.wording_turns import description, fingerprint, quote
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.wording_turn import Approval, Target, WordingTurn, identity

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def schedule(svc: Capabilities) -> bool:
    """Discoveries are the durable input. A browser read or a personal refresh cannot enqueue."""
    repo = svc.repo
    async with repo.transaction(independent=True):
        grant = repo.maintenance_grant()
        if not grant or not grant.allows(datetime.now(UTC)):
            return False
        proof = fingerprint(grant)
        available = await repo.maintenance_available(grant, proof)
        if available <= 0:
            return False
        specs = list(repo.public_wording_services().values())
        listings = await repo.public_mcp_listings(specs)
        for spec in specs:
            listing = listings.get(spec.service_id)
            if (
                not listing
                or listing["status"] != "complete"
                or not grant.allows(listing["finished_at"])
            ):
                continue
            if not await repo.lock_public_wording(spec):
                continue
            try:
                row, tools = await complete_public(
                    repo, spec, spec.revision, listing["content_digest"]
                )
            except WorkbenchError:
                continue
            labels = await repo.label_views(
                None, [reference(spec, row, t["name"], digest(t)) for t in tools]
            )
            pending = {}
            for tool in tools:
                label = labels.get(tool["name"])
                if not label or label.source != "native":
                    continue
                try:
                    description(tool)
                except CapabilityError:
                    continue
                target = Target(
                    name=tool["name"],
                    descriptor_digest=digest(tool),
                    revision=spec.revision,
                )
                pending[identity(spec.service_id, spec.environment, target)] = target
            previous = await repo.wording_tasks(list(pending))
            for scope, target in pending.items():
                if scope in previous:
                    continue
                route, basis, _, _ = await quote(
                    svc, str(grant.owner), scope, spec, grant
                )
                if available < Decimal(route["maximum"]) or not grant.allows(
                    datetime.now(UTC)
                ):
                    return False
                approval = Approval(
                    **target.model_dump(),
                    operation_id=uuid5(NAMESPACE_URL, "sunmoon:mcp-wording:" + scope),
                    basis=basis,
                )
                snap = WordingTurn(
                    owner=grant.owner,
                    sandbox=grant.sandbox,
                    quote=route,
                    request=approval,
                    service=spec.service_id,
                    environment=spec.environment,
                    service_basis=spec.fingerprint,
                    account=None,
                    scope=scope,
                    grant_id=grant.grant_id,
                    grant_basis=proof,
                )
                await enqueue(
                    repo, snap, {"scope": scope, "grant_id": str(grant.grant_id)}
                )
                return True
    return False


async def maintain(
    stores: WorkbenchStores,
    build: Callable[[WorkbenchStore], Capabilities],
    stopping: asyncio.Event,
) -> None:
    log = logging.getLogger(__name__)
    while not stopping.is_set():
        queued = False
        try:
            async with stores() as repo:
                queued = await schedule(build(repo))
        except Exception as exc:
            # Never copy supplier content, personal references or credentials to diagnostics.
            log.warning(
                "Public description maintenance unavailable (%s)", type(exc).__name__
            )
        try:
            await asyncio.wait_for(stopping.wait(), timeout=2 if queued else 60)
        except TimeoutError:
            pass
