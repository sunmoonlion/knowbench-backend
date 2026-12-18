"""Read only after resolving an authorized public deployment or personal asset."""

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import IdempotencyConflict, StaleStateVersion
from app.domain.workbench.operation_labels import Label, Wording


def present(row, personal):
    return Label(
        audience="personal" if personal else "public",
        revision=row.revision if row else 0,
        source=row.source if row else "native",
        wording=Wording(title=row.title, purpose=row.purpose, category=row.category)
        if row
        else None,
    )


class OperationLabels:
    session: AsyncSession

    async def label_views(self, owner, references):
        """Resolve exact public matches before consulting any private correction."""
        if not references:
            return {}
        result = await self.session.execute(
            text("""
            WITH allowed AS (
                SELECT x.*, CASE WHEN p.discovery_id IS NULL THEN x.account END AS connection_id
                FROM jsonb_to_recordset(CAST(:refs AS jsonb)) AS x(
                    ref text, service_id uuid, environment text, native_name text, descriptor_digest text,
                    public_id uuid, account uuid, asset_revision bigint)
                LEFT JOIN workbench_mcp_definitions p ON p.discovery_id=x.public_id
                    AND p.native_name=x.native_name AND p.descriptor_digest=x.descriptor_digest
                    AND p.environment=x.environment AND p.service_id=x.service_id
                WHERE (x.account IS NULL AND p.discovery_id IS NOT NULL) OR
                    EXISTS (SELECT 1 FROM workbench_capability_assets a
                            WHERE a.id=x.account AND a.owner_actor_id=:owner AND a.status='active'
                              AND a.kind='connection' AND a.revision=x.asset_revision
                              AND a.detail->>'service_id'=x.service_id::text)
            )
            SELECT a.ref,a.connection_id,l.* FROM allowed a LEFT JOIN LATERAL (
                SELECT title,purpose,category,revision,source FROM workbench_mcp_labels
                WHERE service_id=a.service_id AND environment=a.environment AND native_name=a.native_name
                AND descriptor_digest=a.descriptor_digest AND connection_id IS NOT DISTINCT FROM a.connection_id
                ORDER BY revision DESC LIMIT 1
            ) l ON true
        """),
            dict(owner=owner, refs=json.dumps(references, default=str)),
        )
        return {
            row.ref: present(
                row if row.revision else None, row.connection_id is not None
            )
            for row in result.mappings()
        }

    async def save_wording(self, spec, asset, actor, body, source, proof):
        key = dict(
            service=spec.service_id,
            env=spec.environment,
            name=body.name,
            digest=body.descriptor_digest,
            account=asset["id"] if asset else None,
        )
        params = dict(
            **key,
            actor=actor,
            op=body.operation_id,
            proof=proof,
            source=source,
            connection_revision=asset["revision"] if asset else None,
            revision=body.label_revision + 1,
            **body.wording.model_dump(),
        )
        # Serialize one definition and one request number. An unrelated account never shares a label.
        for target in ([actor, body.operation_id], list(key.values())):
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,132))"),
                dict(key=json.dumps(target, default=str)),
            )
        existing = (
            await self.session.execute(
                text("""
            SELECT request_digest FROM workbench_mcp_labels WHERE editor=:actor AND operation_id=:op
        """),
                params,
            )
        ).scalar_one_or_none()
        if existing and existing != proof:
            raise IdempotencyConflict(
                "A different correction already used this request"
            )
        latest = (
            (
                await self.session.execute(
                    text("""
            SELECT revision,title,purpose,category,source FROM workbench_mcp_labels
            WHERE service_id=:service AND environment=:env AND native_name=:name AND descriptor_digest=:digest
            AND connection_id IS NOT DISTINCT FROM CAST(:account AS uuid) ORDER BY revision DESC LIMIT 1
        """),
                    params,
                )
            )
            .mappings()
            .one_or_none()
        )
        current = present(latest, asset is not None)
        if existing:
            return current
        if current.revision != body.label_revision or (
            source == "model" and current.source != "native"
        ):
            raise StaleStateVersion("Review the current explanation before saving")
        row = (
            (
                await self.session.execute(
                    text("""
            INSERT INTO workbench_mcp_labels
                (service_id,environment,native_name,descriptor_digest,connection_id,connection_revision,
                revision,source,title,purpose,category,editor,operation_id,request_digest)
            VALUES (:service,:env,:name,:digest,:account,:connection_revision,:revision,
                 :source,:title,:purpose,:category,:actor,:op,:proof)
            RETURNING revision,title,purpose,category,source
        """),
                    params,
                )
            )
            .mappings()
            .one()
        )
        return present(row, asset is not None)
