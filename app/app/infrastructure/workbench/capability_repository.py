"""Tool and skill center storage. Selection and actual use have separate owners."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.capabilities import DiscoverySettings
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.tool_operations import OperationCatalog
from app.infrastructure.workbench.action_projection import row
from app.infrastructure.workbench.catalog_entries import entry
from app.infrastructure.workbench.catalog_search import CatalogSearch
from app.infrastructure.workbench.connection_changes import ConnectionRepository
from app.infrastructure.workbench.connection_credentials import AccountCredentials
from app.infrastructure.workbench.connection_setup import ConnectionSetups
from app.infrastructure.workbench.conversation_programs import (
    ConversationPrograms,
)
from app.infrastructure.workbench.link_actions import LinkActions
from app.infrastructure.workbench.mcp_refresh import RefreshRepository
from app.infrastructure.workbench.operation_defaults import DefaultRepository
from app.infrastructure.workbench.operation_labels import OperationLabels
from app.infrastructure.workbench.skill_imports import SkillImports


class CapabilityRepositoryMixin(
    ConversationPrograms,
    CatalogSearch,
    LinkActions,
    OperationLabels,
    SkillImports,
    DefaultRepository,
    RefreshRepository,
    ConnectionRepository,
    AccountCredentials,
    ConnectionSetups,
):
    default_catalog: OperationCatalog
    session: AsyncSession
    transaction: Callable[[], AbstractAsyncContextManager[Any]]

    async def _visible(self, owner, items, *, lock=False):
        from app.domain.workbench.capabilities import external_account
        from app.domain.workbench.mcp_services import current_service

        connections = [
            v
            for v in items
            if v["kind"] == "connection"
            and not external_account(v)
            and v["status"] != "disconnected"
        ]
        if connections:
            directory = await self.personal_mcp_services(owner, lock=lock)
            states = await self.refresh_states(owner, connections)
            for v in connections:
                sync = states.get(v["id"])
                if (
                    sync
                    and (sync["publication_revision"] or sync["revision"])
                    == v["revision"]
                ):
                    v["mcp_sync"] = sync
                service = current_service(directory, v["detail"])
                if not service and v["status"] != "disconnected":
                    v["status"] = "disabled"
                    v["detail"] = {**v["detail"], "service_unavailable": True}
        return items

    async def public_mcp_listings(self, specs):
        from app.infrastructure.workbench.mcp_discovery import public_listings

        return await public_listings(self.session, specs)

    async def mcp_account_links(self, owner, services):
        rows = await self.session.execute(
            text("""
          SELECT id::text,name,detail->>'account_label' account_label,
            detail->>'service_id' service_id,detail->'service_revision' service_revision
          FROM workbench_capability_assets
          WHERE owner_actor_id=:owner AND kind='connection' AND status!='disconnected'
            AND detail->>'service_id'=ANY(CAST(:services AS text[]))
            AND COALESCE(detail#>>'{oauth,protocol}','mcp')='mcp'
          ORDER BY updated_at DESC,id"""),
            dict(owner=owner, services=services),
        )
        return [dict(row) for row in rows.mappings()]

    async def personal_mcp_services(self, owner, *, lock=False, service_id=None):
        from app.infrastructure.workbench.mcp_deployments import personal_services
        from app.infrastructure.workbench.mcp_rules import admitted

        directory = await personal_services(
            self.session, owner, lock=lock, service_id=service_id
        )
        self.default_catalog.replace(await admitted(self.session, directory))
        return directory

    async def capability_assets(
        self,
        owner,
        *,
        lock=False,
        current_only=False,
        asset_ids=None,
        connections_only=False,
    ):
        params = {"o": owner}
        if asset_ids is not None:
            if not asset_ids:
                return []
            params["ids"] = list(asset_ids)
        rows = (
            await self.session.execute(
                text(
                    "SELECT id,owner_actor_id,kind,name,revision,status,"
                    "detail,created_at,updated_at FROM workbench_capability_assets "
                    "WHERE owner_actor_id=:o "
                    + (
                        "AND kind='connection' AND catalog_entry IS NOT NULL "
                        if connections_only
                        else ""
                    )
                    + (
                        "AND id=ANY(CAST(:ids AS uuid[])) "
                        if asset_ids is not None
                        else ""
                    )
                    + (
                        "AND (kind<>'skill' OR id IN (SELECT current_id FROM workbench_skill_installations)) "
                        if current_only
                        else ""
                    )
                    + "ORDER BY id"
                    + (" FOR UPDATE" if lock else "")
                ),
                params,
            )
        ).mappings()
        return await self._visible(owner, [row(r) for r in rows], lock=lock)

    async def capability_asset(self, owner, asset_id, *, lock=False):
        q = (
            "SELECT * FROM workbench_capability_assets WHERE owner_actor_id=:o AND id=:id"
            + (" FOR UPDATE" if lock else "")
        )
        r = (
            (await self.session.execute(text(q), {"o": owner, "id": asset_id}))
            .mappings()
            .first()
        )
        if not r:
            raise NotFound("capability not found")
        return (await self._visible(owner, [row(r)], lock=lock))[0]

    async def skill_file(self, owner, asset_id, path):
        data = (
            await self.session.execute(
                text("""
            SELECT f.data FROM workbench_skill_files f
            JOIN workbench_capability_assets a ON a.id=f.asset_id
            WHERE a.owner_actor_id=:owner AND a.kind='skill' AND a.status <> 'disconnected'
              AND f.asset_id=:id AND f.path=:path
        """),
                {"owner": owner, "id": asset_id, "path": path},
            )
        ).scalar_one_or_none()
        if data is None:
            raise NotFound("Skill file not found")
        return bytes(data)

    async def skill_package_files(self, owner, asset_id):
        rows = await self.session.execute(
            text("""
            SELECT f.path,f.data FROM workbench_skill_files f
            JOIN workbench_capability_assets a ON a.id=f.asset_id
            WHERE a.owner_actor_id=:owner AND a.kind='skill' AND f.asset_id=:id
        """),
            {"owner": owner, "id": asset_id},
        )
        return {path: bytes(data) for path, data in rows}

    async def capability_insert(self, asset, *, resources=None, credential=None):
        async with self.transaction():
            result = (
                (
                    await self.session.execute(
                        text("""INSERT INTO workbench_capability_assets
            (id,owner_actor_id,kind,name,status,detail,catalog_entry,credential_ref,request_id,request_digest)
            VALUES (:id,:owner_actor_id,:kind,:name,:status,cast(:detail as jsonb),cast(:entry as jsonb),:ref,:request_id,:request_digest)
            ON CONFLICT (owner_actor_id,request_id) DO NOTHING RETURNING *"""),
                        {
                            **asset,
                            "entry": entry(
                                asset["kind"], asset["name"], asset["detail"]
                            ),
                            "detail": json.dumps(asset["detail"]),
                            "ref": credential.ref if credential else None,
                        },
                    )
                )
                .mappings()
                .first()
            )
            if result:
                if credential:
                    await self.save_account_credential(
                        asset["owner_actor_id"], asset["id"], credential
                    )
                if resources:
                    await self.session.execute(
                        text("""
                        INSERT INTO workbench_skill_files(asset_id,path,data)
                        VALUES (:id,:path,:data)
                    """),
                        [
                            {"id": asset["id"], "path": path, "data": data}
                            for path, data in resources.items()
                        ],
                    )
                return row(result)
            existing = (
                (
                    await self.session.execute(
                        text(
                            "SELECT * FROM workbench_capability_assets WHERE owner_actor_id=:o AND request_id=:r"
                        ),
                        {"o": asset["owner_actor_id"], "r": asset["request_id"]},
                    )
                )
                .mappings()
                .one()
            )
            if existing["request_digest"] != asset["request_digest"]:
                raise IdempotencyConflict("request id was used with other content")
            return row(existing)

    async def capability_update(
        self, owner, asset_id, revision, *, status, detail, credential=None
    ):
        erase = (
            status in ("disconnected", "reauth_required")
            or detail.get("auth") == "none"
        )
        if erase and credential:
            raise ValueError("Cannot keep credentials for an inactive account")
        detail = {k: v for k, v in detail.items() if k != "service_unavailable"}
        result = (
            (
                await self.session.execute(
                    text("""UPDATE workbench_capability_assets
          SET revision=revision+1,status=:status,detail=cast(:detail as jsonb),catalog_entry=cast(:entry as jsonb)||jsonb_build_object('terms',jsonb_build_array(catalog_entry#>>'{terms,0}',cast(:entry as jsonb)#>>'{terms,1}')),updated_at=now(),
            credential_ref=CASE WHEN :erase THEN NULL ELSE coalesce(cast(:ref as uuid),credential_ref) END
          WHERE id=:id AND owner_actor_id=:o AND revision=:revision AND kind='connection'
            AND (status!='disconnected' OR :status='disconnected')
          RETURNING *"""),
                    dict(
                        id=asset_id,
                        o=owner,
                        revision=revision,
                        status=status,
                        detail=json.dumps(detail),
                        entry=entry("connection", "", detail),
                        erase=erase,
                        ref=credential.ref if credential else None,
                    ),
                )
            )
            .mappings()
            .first()
        )
        if not result:
            raise StaleStateVersion("capability changed; reload before saving")
        updated = row(result)
        if updated["kind"] == "connection" and (erase or credential):
            await self.save_account_credential(owner, asset_id, credential)
        if status != "active":
            await self.clear_connection_defaults(owner, updated, "inactive")
        return updated

    async def discovery_settings(self, owner):
        row = (
            (
                await self.session.execute(
                    text("""
            SELECT chat,work,revision FROM workbench_skill_discovery WHERE owner_actor_id=:owner ORDER BY revision DESC LIMIT 1
        """),
                    {"owner": owner},
                )
            )
            .mappings()
            .first()
        )
        return DiscoverySettings.model_validate(
            row or {"chat": True, "work": True, "revision": 0}
        )

    async def update_discovery(self, owner, body):
        async with self.transaction():
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:actor,120))"),
                {"actor": str(owner)},
            )
            prior = (
                (
                    await self.session.execute(
                        text("""
                SELECT chat,work,revision FROM workbench_skill_discovery WHERE owner_actor_id=:owner AND operation_id=:operation_id
            """),
                        {"owner": owner, "operation_id": body.operation_id},
                    )
                )
                .mappings()
                .first()
            )
            updated = DiscoverySettings(
                chat=body.chat, work=body.work, revision=body.revision + 1
            )
            if prior:
                if dict(prior) != updated.model_dump():
                    raise IdempotencyConflict(
                        "Discovery settings differ for this operation"
                    )
                return updated
            if (await self.discovery_settings(owner)).revision != body.revision:
                raise StaleStateVersion(
                    "Check the current discovery settings before saving"
                )
            await self.session.execute(
                text("""
              INSERT INTO workbench_skill_discovery(owner_actor_id,revision,operation_id,chat,work)
              VALUES (:owner,:revision,:operation_id,:chat,:work)
            """),
                {
                    "owner": owner,
                    "operation_id": body.operation_id,
                    **updated.model_dump(),
                },
            )
            return updated
