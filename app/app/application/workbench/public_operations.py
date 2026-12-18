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
    return await page(svc.repo, svc.operations, spec, revision, basis, q, offset)


async def complete_public(repo, spec, revision, basis):
    row = (await repo.public_mcp_listings([spec])).get(spec.service_id)
    if not row or row["status"] != "complete":
        raise NotFound("No public operations")
    if revision != spec.revision or (
        basis is not None and row["content_digest"] != basis
    ):
        raise StaleStateVersion("The public listing changed. Check the service again.")
    tools = await repo.staged_operations(row["id"])
    if (
        tools is None
        or len(tools) != row["count"]
        or fingerprint(tools) != row["content_digest"]
    ):
        raise StaleStateVersion("The public listing is incomplete")
    return row, tools


async def page(repo, operations, spec, revision, basis, q, offset):
    from app.application.workbench.operation_labels import reference

    row, tools = await complete_public(repo, spec, revision, basis)
    labels = await repo.label_views(
        None, [reference(spec, row, tool["name"], digest(tool)) for tool in tools]
    )
    term = q.strip().casefold()

    def matches(tool):
        if not term:
            return True
        fields = [tool["name"], tool["description"]]
        label = labels.get(tool["name"])
        if label and label.wording:
            fields.extend(label.wording.model_dump().values())
        return any(term in field.casefold() for field in fields)

    matches_list = sorted(
        filter(matches, tools), key=lambda tool: (tool["name"].casefold(), tool["name"])
    )
    items = []
    for tool in matches_list[offset : offset + 10]:
        proof = digest(tool)
        try:
            policy = operations.require_source(spec.url, tool["name"], proof)
        except CapabilityError:
            reviewed = None
        else:
            reviewed = dict(
                **policy.lookup_terms(),
                operation=policy.operation,
                version=policy.version,
                effect=policy.effect,
            )
        items.append(
            dict(
                **tool,
                label=labels.get(tool["name"]),
                descriptor_digest=proof,
                reviewed=reviewed,
            )
        )
    return dict(
        service_id=spec.service_id,
        revision=revision,
        listing=listing_summary(row),
        items=items,
        total=len(matches_list),
        offset=offset,
    )
