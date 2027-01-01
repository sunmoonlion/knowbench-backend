"""Read only after resolving an authorized public deployment or personal asset."""

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import IdempotencyConflict, StaleStateVersion
from app.domain.workbench.operation_labels import Label, Wording

# Both callers provide an already scoped reference x. A private variant must not
# borrow the public caption of an operation with a different descriptor.
VISIBLE_LABEL = """
 LEFT JOIN workbench_mcp_definitions released ON released.discovery_id=x.public_id
    AND released.native_name=x.native_name AND released.descriptor_digest=x.descriptor_digest
    AND released.environment=x.environment AND released.service_id=x.service_id
 CROSS JOIN LATERAL (SELECT CASE WHEN released.discovery_id IS NULL THEN x.account END) scope(connection_id)
 LEFT JOIN LATERAL (
    SELECT title,purpose,category,revision,source FROM workbench_mcp_labels
    WHERE service_id=x.service_id AND environment=x.environment AND native_name=x.native_name
      AND descriptor_digest=x.descriptor_digest AND connection_id IS NOT DISTINCT FROM scope.connection_id
    ORDER BY revision DESC LIMIT 1
 ) wording ON true
"""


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

    def maintenance_grant(self):
        from core.config import get_settings

        return get_settings().workbench_mcp_maintenance

    def public_wording_services(self):
        from app.infrastructure.workbench.mcp_deployments import get_settings, registry

        # No restricted service is eligible for the platform-wide maintenance queue.
        return {
            k: s
            for k, s in registry(get_settings()).items()
            if s.audience == "personal"
        }

    async def lock_public_wording(self, spec):
        from app.infrastructure.workbench.mcp_deployments import latest, state

        return state(spec, await latest(self.session, spec, lock=True)) == "ready"

    async def wording_history(self, owner, account, revision):
        rows = await self.session.execute(
            text("""
            SELECT DISTINCT ON (pack_snapshot#>>'{request,descriptor_digest}')
                pack_snapshot#>>'{request,descriptor_digest}' AS descriptor,
                pack_snapshot->>'scope' AS scope
            FROM workbench_tasks
            WHERE pack_source='mcp-wording' AND owner_actor_id=:owner AND pack_snapshot->>'account'=:account
              AND (pack_snapshot#>>'{request,revision}')::bigint=:revision
            ORDER BY descriptor,created_at DESC,id DESC
        """),
            dict(owner=owner, account=str(account), revision=revision),
        )
        return dict(rows.tuples().all())

    async def wording_tasks(self, scopes, *, owner=None):
        if not scopes:
            return {}
        result = await self.session.execute(
            text("""
            SELECT * FROM workbench_tasks
            WHERE pack_source='mcp-wording' AND pack_snapshot->>'scope'=ANY(CAST(:scopes AS text[]))
              AND ((CAST(:owner AS uuid) IS NULL AND pack_snapshot->>'grant_id' IS NOT NULL)
                OR (owner_actor_id=:owner AND pack_snapshot->>'grant_id' IS NULL))
        """),
            dict(scopes=scopes, owner=owner),
        )
        return {r["pack_snapshot"]["scope"]: dict(r) for r in result.mappings()}

    async def maintenance_available(self, grant, proof):
        from decimal import Decimal

        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:grant,133))"),
            dict(grant=str(grant.grant_id)),
        )
        # A grant is immutable and consumed conservatively at the approved ceiling.
        used, changed = (
            await self.session.execute(
                text("""
            SELECT COALESCE(sum((budget->>'limit')::numeric),0),
                bool_or(pack_snapshot->>'grant_basis' IS DISTINCT FROM :proof)
            FROM workbench_tasks WHERE pack_source='mcp-wording'
               AND pack_snapshot->>'grant_id'=:grant
        """),
                dict(grant=str(grant.grant_id), proof=proof),
            )
        ).one()
        return Decimal(0) if changed else grant.maximum - used

    async def label_views(self, owner, references):
        """Resolve exact public matches before consulting any private correction."""
        if not references:
            return {}
        result = await self.session.execute(
            text(f"""
            SELECT x.ref,scope.connection_id,wording.*
            FROM jsonb_to_recordset(CAST(:refs AS jsonb)) AS x(
                ref text, service_id uuid, environment text, native_name text, descriptor_digest text,
                public_id uuid, account uuid, asset_revision bigint)
            {VISIBLE_LABEL}
            WHERE (x.account IS NULL AND released.discovery_id IS NOT NULL) OR
                  EXISTS (SELECT 1 FROM workbench_capability_assets a
                          WHERE a.id=x.account AND a.owner_actor_id=:owner AND a.status='active'
                            AND a.kind='connection' AND a.detail->>'service_id'=x.service_id::text)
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
