"""Project labels only onto authorized UI results. Native definitions stay unchanged."""

from app.domain.workbench.capabilities import digest, external_account, tool_key
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.mcp_services import current_service
from app.domain.workbench.tool_registry import (
    ToolRegistration,
    connection_registration,
    operation_held,
)


def reference(spec, listing, name, proof, *, asset=None):
    return dict(
        ref=tool_key(asset["id"], name) if asset else name,
        service_id=spec.service_id,
        environment=spec.environment,
        native_name=name,
        descriptor_digest=proof,
        public_id=listing["id"]
        if listing and listing["status"] == "complete"
        else None,
        account=asset["id"] if asset else None,
        asset_revision=asset["revision"] if asset else None,
    )


def visible(asset):
    return (
        asset["kind"] == "connection"
        and asset["status"] == "active"
        and not external_account(asset)
        and bool(asset["detail"].get("service_id"))
        and not asset["detail"].get("service_unavailable")
    )


async def account_labels(repo, owner, assets):
    assets = [a for a in assets if visible(a)]
    if not assets:
        return {}
    directory = await repo.personal_mcp_services(owner)
    matched = [
        (a, spec) for a in assets if (spec := current_service(directory, a["detail"]))
    ]
    listings = await repo.public_mcp_listings([spec for _, spec in matched])
    refs = []
    for a, spec in matched:
        for tool in a["detail"].get("tools", []):
            if not operation_held(a, tool["name"]):
                proof = ToolRegistration.discover(
                    "mcp", spec.url, tool
                ).descriptor_digest
                refs.append(
                    reference(
                        spec,
                        listings.get(spec.service_id),
                        tool["name"],
                        proof,
                        asset=a,
                    )
                )
    return await repo.label_views(owner, refs)


async def personal_definition(repo, owner, asset_id, body):
    asset = await repo.capability_asset(owner, asset_id, lock=True)
    if not visible(asset):
        raise NotFound("Connection unavailable")
    if (
        asset["revision"] != body.revision
        or asset.get("mcp_sync", {}).get("status") == "fetching"
    ):
        raise StaleStateVersion("Review the current account listing")
    spec = current_service(
        await repo.personal_mcp_services(owner, lock=True), asset["detail"]
    )
    if not spec:
        raise NotFound("Connection unavailable")
    tool = connection_registration(asset, body.name)
    if tool.descriptor_digest != body.descriptor_digest:
        raise StaleStateVersion("The operation changed")
    listing = (await repo.public_mcp_listings([spec])).get(spec.service_id)
    ref = reference(spec, listing, tool.name, tool.descriptor_digest, asset=asset)
    label = (await repo.label_views(owner, [ref])).get(ref["ref"])
    if not label or label.audience != "personal":
        raise NotFound("Private operation unavailable")
    return spec, asset, tool, label


async def correct_private(svc, owner, asset_id, body):
    async with svc.repo.transaction(independent=True):
        spec, asset, tool, _ = await personal_definition(
            svc.repo, owner, asset_id, body
        )
        await svc.repo.retain_account_contracts(spec, [tool.descriptor()])
        proof = digest(
            ["owner", str(asset_id), spec.fingerprint, body.model_dump(mode="json")]
        )
        return await svc.repo.save_wording(spec, asset, owner, body, "owner", proof)
