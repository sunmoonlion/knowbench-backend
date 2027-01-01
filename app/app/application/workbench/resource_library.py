"""User-owned connections and complete Skill installations."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from app.application.classification_replica import Replica
from app.application.ports.oauth import PageRecorder
from app.application.workbench.operation_labels import account_labels
from app.application.workbench.public_operations import listing_summary
from app.application.workbench.resource_catalog import source_units
from app.application.workbench.skill_programs import programs_for
from app.application.workbench.tool_registry import (
    mcp_catalog,
    operation_evidence,
)
from app.domain.workbench.capabilities import (
    CapabilityError,
    ConnectionCreate,
    ConnectionRenew,
    digest,
    external_account,
    public_asset,
    tool_key,
)
from app.domain.workbench.connection_credentials import unseal
from app.domain.workbench.mcp_refresh import summary
from app.domain.workbench.mcp_services import McpService
from app.domain.workbench.operation_defaults import (
    reviewed_operation,
)
from app.domain.workbench.skill_dependencies import SkillOperations
from app.domain.workbench.tool_operations import (
    McpOperation,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


class ResourceLibrary:
    def __init__(self, services: Capabilities) -> None:
        self.services = services
        self.repo = services.repo

    def operation(self, asset: dict[str, Any], tool: dict[str, Any]) -> McpOperation:
        return reviewed_operation(self.services.operations, asset, tool)

    async def bearer(
        self, owner: str, asset: dict[str, Any], *, resume: bool = False
    ) -> str | None:
        if asset["detail"].get("auth") == "none":
            return None
        if asset["detail"].get("auth") != "bearer":
            raise CapabilityError("OAuth credentials require a live connection binding")
        record, _ = await self.repo.account_credential(owner, asset, maintenance=resume)
        value = unseal(
            self.services.cipher, owner, asset["id"], asset["detail"], record
        )
        if not isinstance(value, str):
            raise CapabilityError("Expected a bearer credential")
        return value

    async def installation(
        self,
        owner: str,
        kind: Literal["skill", "connection"],
        asset_id: UUID | None,
        revision: int | None,
        *,
        client: Replica | None = None,
        q: str = "",
        after: UUID | None = None,
        service_id: UUID | None = None,
    ) -> dict[str, Any]:
        from app.domain.workbench.errors import NotFound, StaleStateVersion

        if (asset_id is None) != (revision is None):
            raise CapabilityError("Choose an installation and its revision together")
        if (q or after or service_id) and (
            kind != "connection" or asset_id or (service_id and (after or q))
        ):
            raise CapabilityError("Invalid service filters")
        services = []
        next_service = None
        options = []
        asset = selected = None
        if kind == "connection" and not asset_id:
            directory = await self.repo.personal_mcp_services(owner)
            term = q.strip().casefold()
            for s in sorted(
                directory.values(),
                key=lambda spec: (
                    spec.name.casefold() != term,
                    spec.provider.casefold(),
                    spec.service_id,
                ),
            ):
                if service_id and s.service_id != service_id:
                    continue
                if (
                    term
                    and term not in s.name.casefold()
                    and term not in s.purpose.casefold()
                ):
                    continue
                auth = [
                    method
                    for method in s.authentication
                    if method == "none" or self.services.cipher is not None
                ]
                if not auth or (
                    s.provider_id and s.provider_id not in self.services.oauth.providers
                ):
                    continue
                services.append(
                    dict(
                        service_id=str(s.service_id),
                        revision=s.revision,
                        name=s.name,
                        provider=s.provider,
                        purpose=s.purpose,
                        authentication=auth,
                        verifies_bearer=bool(s.account_url),
                        locations=list(s.locations),
                        authorization=self.services.oauth.terms(s.provider_id),
                        accounts=[],
                        protocol="mcp",
                    )
                )
            if after:
                offset = next(
                    (
                        j + 1
                        for j, v in enumerate(services)
                        if v["service_id"] == str(after)
                    ),
                    None,
                )
                if offset is None:
                    raise StaleStateVersion("The directory changed. Read it again.")
                services = services[offset:]
            if len(services) > 12:
                services = services[:12]
                next_service = services[-1]["service_id"]
            if services:
                by_id = {s["service_id"]: s for s in services}
                specs = [directory[uuid.UUID(key)] for key in by_id]
                public = await self.repo.public_mcp_listings(specs)
                for service in specs:
                    by_id[str(service.service_id)]["public_listing"] = listing_summary(
                        public.get(service.service_id)
                    )
                for link in await self.repo.mcp_account_links(owner, list(by_id)):
                    item = by_id[link.pop("service_id")]
                    if item["revision"] == link.pop("service_revision"):
                        item["accounts"].append(link)
        if asset_id or kind == "skill":
            reviewed = (
                SkillOperations(
                    self.services.operations,
                    await self.repo.capability_assets(owner, connections_only=True),
                )
                if kind == "skill"
                else None
            )
            if asset_id:
                selected = await self.repo.capability_asset(owner, str(asset_id))
                if selected["kind"] != kind or external_account(selected):
                    raise NotFound("Installation not found")
                if selected["revision"] != revision:
                    raise StaleStateVersion(
                        "Installation changed. Reload the resource list."
                    )
                asset = (
                    reviewed.public_asset(
                        selected,
                        programs=await programs_for(self.repo, owner, [selected]),
                    )
                    if reviewed is not None
                    else public_asset(selected)
                )
            if reviewed is not None:
                options = reviewed.options()
        history = None
        if selected and kind == "skill" and selected["status"] != "disconnected":
            from app.application.workbench.skill_versions import (
                history as edition_history,
            )

            history = edition_history(
                await self.repo.skill_editions(owner, selected["id"])
            )
            if history["pin"]["asset_id"] != selected["id"]:
                raise StaleStateVersion("Review the current installation")
        published_count = None
        if selected and kind == "connection" and selected["detail"].get("service_id"):
            directory = await self.repo.personal_mcp_services(owner)
            spec = directory.get(uuid.UUID(str(selected["detail"]["service_id"])))
            if spec and spec.revision == selected["detail"].get("service_revision"):
                published = (await self.repo.public_mcp_listings([spec])).get(
                    spec.service_id
                )
                if published and published["status"] == "complete":
                    published_count = published["count"]
        units = {}
        if asset_id and selected:
            versions = await source_units(
                self.services,
                owner,
                "skill" if kind == "skill" else "mcp",
                asset_id,
                client=client,
            )
            units = versions.get(selected["revision"], {})
        evidence = operation_evidence(self.services.operations, asset, selected)
        if evidence and selected:
            labels = await account_labels(self.repo, owner, [selected])
            prior = (
                await self.repo.wording_history(
                    owner, selected["id"], selected["revision"]
                )
                if any(label.audience == "personal" for label in labels.values())
                else {}
            )
            for key, label in labels.items():
                if key in evidence:
                    evidence[key]["label"] = label
                    if (
                        label.audience == "personal"
                        and evidence[key]["descriptor_digest"] in prior
                    ):
                        evidence[key]["has_wording_turn"] = True
        affected = []
        if selected and (sync := selected.get("mcp_sync")):
            names = set(sync["held"])
            if sync["status"] in ("unknown", "incomplete", "stale"):
                names.update(tool["name"] for tool in selected["detail"]["tools"])
            affected = await self.repo.connected_sessions(
                owner,
                selected["id"],
                {tool_key(selected["id"], name): name for name in names},
            )
        return {
            "asset": asset,
            "history": history,
            "platform_offers": [
                item.offer for item in self.services.platform_skills.values()
            ]
            if kind == "skill"
            else [],
            "authorization": self.services.oauth.terms(
                (selected["detail"].get("oauth") or {}).get("provider_id")
            )
            if selected
            else None,
            "affected_sessions": affected,
            "operation_evidence": evidence,
            "units": units,
            "published_count": published_count,
            "refresh": summary(selected),
            "connection_change": await self.repo.mcp_connection_receipt(
                owner, str(asset_id)
            )
            if asset_id and kind == "connection"
            else None,
            "services": services,
            "next_service": next_service,
            "requirements": options,
            "runtime_enabled": bool(self.services.runtime_url),
            "script_execution_enabled": self.services.script_executor is not None,
        }

    async def installed_instructions(self, owner: str, asset_id: str) -> str:
        # The installer may inspect their own stored version, including a disabled one.
        data = await self.repo.skill_file(owner, asset_id, "SKILL.md")
        return data.decode("utf-8")

    async def discover(
        self,
        owner: str,
        url: str,
        token: str | None,
        *,
        record_page: PageRecorder | None = None,
        paired: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        if url in self.services.oauth.urls:
            raise CapabilityError("This connection requires provider authorization")
        if ops := self.services.operations.lookup_operations(url):
            if token:
                raise CapabilityError(
                    "An interactive operation cannot accept a credential"
                )
            if paired:
                from app.application.workbench.link_discovery import (
                    discover as local_discover,
                )

                tools = await local_discover(
                    self.services, owner, ops, paired, record_page=record_page
                )
            else:
                from app.application.workbench.browser_lookup import discover

                tools = await discover(
                    self.services.browser_executor,
                    [op for op in ops if op.browser],
                    owner,
                    record_page=record_page,
                )
        elif paired:
            raise CapabilityError("The paired connection lost its reviewed binding")
        elif (
            self.services.task_outputs_url
            and url == self.services.task_outputs_url
            and not token
        ):
            from app.application.workbench.task_output_reader import descriptor

            tools = [descriptor()]
            if record_page:
                await record_page(1, tools, None)
        else:
            tools = await self.services.remote.discover(
                url, token, record_page=record_page
            )
        return mcp_catalog(url, tools).descriptors()

    async def require_service(
        self, owner: str, detail: dict[str, Any], *, lock: bool = False
    ) -> McpService:
        from app.domain.workbench.mcp_services import current_service

        service = current_service(
            await self.repo.personal_mcp_services(owner, lock=lock), detail
        )
        if not service:
            raise CapabilityError("This service is unavailable or has changed")
        return service

    async def bearer_identity(
        self, service: McpService, token: str | None, *, expected: str | None = None
    ) -> dict[str, str]:
        from app.domain.workbench.capabilities import CapabilityReauthRequired

        if not service.account_url or not token:
            if expected:
                raise CapabilityReauthRequired("The account cannot be verified")
            return {}
        subject, label = await self.services.oauth.account_identity(service, token)
        key = digest([service.account_url, subject])
        if expected and key != expected:
            from app.domain.workbench.capabilities import DifferentAccount

            raise DifferentAccount("Use a new connection for a different account")
        return {"bearer_subject": key, "account_label": label}

    async def create_connection(
        self, owner: str, body: ConnectionCreate, *, handoff: UUID | None = None
    ) -> dict[str, Any]:
        from app.application.workbench.connection_setup import connect

        return await connect(self.services, owner, body, handoff=handoff)

    async def renew(
        self,
        owner: str,
        asset_id: str,
        body: ConnectionRenew,
        *,
        handoff: UUID | None = None,
    ) -> dict[str, Any]:
        from app.application.workbench.connection_setup import connect

        return await connect(
            self.services, owner, body, target=asset_id, handoff=handoff
        )
