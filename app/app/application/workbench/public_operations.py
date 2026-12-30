"""Inspect a deployed anonymous listing. Never use an account list as fallback."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.mcp_refresh import fingerprint
from app.domain.workbench.mcp_services import McpService
from app.domain.workbench.tool_operations import OperationCatalog

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


def listing_summary(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    return dict(
        status=row["status"],
        checked_at=row["finished_at"],
        count=row["count"],
        digest=row["content_digest"],
    )


async def personal_page(
    svc: Capabilities,
    owner: str,
    service_id: UUID,
    revision: int,
    basis: str | None,
    q: str,
    offset: int,
) -> dict[str, Any]:
    spec = (await svc.repo.personal_mcp_services(owner, service_id=service_id)).get(
        service_id
    )
    if not spec:
        raise NotFound("Service unavailable")
    return await page(svc.repo, svc.operations, spec, revision, basis, q, offset)


async def _public_revision(
    repo: WorkbenchStore, spec: McpService, revision: int, basis: str | None
) -> dict[str, Any]:
    row = (await repo.public_mcp_listings([spec])).get(spec.service_id)
    if not row or row["status"] != "complete":
        raise NotFound("No public operations")
    if revision != spec.revision or (
        basis is not None and row["content_digest"] != basis
    ):
        raise StaleStateVersion("The public listing changed. Check the service again.")
    return row


async def complete_public(
    repo: WorkbenchStore, spec: McpService, revision: int, basis: str | None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    row = await _public_revision(repo, spec, revision, basis)
    tools = await repo.staged_operations(row["id"])
    if (
        tools is None
        or len(tools) != row["count"]
        or fingerprint(tools) != row["content_digest"]
    ):
        raise StaleStateVersion("The public listing is incomplete")
    return row, tools


async def page(
    repo: WorkbenchStore,
    operations: OperationCatalog,
    spec: McpService,
    revision: int,
    basis: str | None,
    q: str,
    offset: int,
) -> dict[str, Any]:
    row = await _public_revision(repo, spec, revision, basis)
    policies = [
        dict(
            name=op.tool_name,
            pin=op.descriptor_digest,
            agent=op.agent_approved,
            direct=op.direct_approved,
        )
        for op in operations.listing_operations({spec.url})
    ]
    totals, page_rows = await repo.public_operation_page(
        row["id"], row["content_digest"], spec.fingerprint, policies, q, offset
    )
    items = []
    for tool, label in page_rows:
        proof = digest(tool)
        try:
            policy = operations.require_source(spec.url, tool["name"], proof)
        except CapabilityError:
            policy = None
        reviewed = None
        if policy:
            reviewed = dict(
                agent_approved=policy.agent_approved,
                direct_approved=policy.direct_approved,
                **policy.lookup_terms(),
                operation=policy.operation,
                version=policy.version,
                effect=policy.effect,
            )
        items.append(
            dict(
                **tool,
                label=label,
                descriptor_digest=proof,
                reviewed=reviewed,
            )
        )
    return dict(
        service_id=spec.service_id,
        revision=revision,
        listing=listing_summary(row),
        items=items,
        **totals,
        offset=offset,
    )
