"""Inspect a deployed anonymous listing. Never use an account list as fallback."""

from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.mcp_refresh import fingerprint


def listing_summary(row):
    if not row:
        return None
    return dict(
        status=row["status"],
        checked_at=row["finished_at"],
        count=row["count"],
        digest=row["content_digest"],
    )


async def personal_page(svc, owner, service_id, revision, basis, q, offset):
    spec = (await svc.repo.personal_mcp_services(owner)).get(service_id)
    if not spec:
        raise NotFound("Service unavailable")
    row = (await svc.repo.public_mcp_listings([spec])).get(service_id)
    if not row or row["status"] != "complete":
        raise NotFound("No public operations")
    if revision != spec.revision or row["content_digest"] != basis:
        raise StaleStateVersion("The public listing changed. Check the service again.")
    tools = await svc.repo.staged_operations(row["id"])
    if tools is None or len(tools) != row["count"] or fingerprint(tools) != basis:
        raise StaleStateVersion("The public listing is incomplete")
    term = q.strip().casefold()
    matches = sorted(
        (
            t
            for t in tools
            if not term
            or term in t["name"].casefold()
            or term in t["description"].casefold()
        ),
        key=lambda t: (t["name"].casefold(), t["name"]),
    )
    items = []
    for tool in matches[offset : offset + 10]:
        proof = digest(tool)
        try:
            policy = svc.operations.require_source(spec.url, tool["name"], proof)
        except CapabilityError:
            reviewed = None
        else:
            reviewed = dict(
                **({"browser": policy.browser.preview()} if policy.browser else {}),
                operation=policy.operation,
                version=policy.version,
                effect=policy.effect,
            )
        items.append(dict(**tool, descriptor_digest=proof, reviewed=reviewed))
    return dict(
        service_id=service_id,
        revision=revision,
        listing=listing_summary(row),
        items=items,
        total=len(matches),
        offset=offset,
    )
