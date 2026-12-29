"""Owner-scoped directory read. Authorization, totals and the page use the same statement."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.resource_catalog import Resource, ResourceSearch
from app.domain.workbench.tool_operations import OperationCatalog
from app.infrastructure.workbench.catalog_entries import fold
from app.infrastructure.workbench.program_controls import PROGRAM_STATE
from app.infrastructure.workbench.program_recommendations import (
    LATEST_CHOICE,
    RECOMMENDED,
)

# Reads only connection pins and the approval summaries for installed services.
# The view is for discovery. It is never a proof accepted at dispatch.
_CONNECTIONS = """
services AS (
 SELECT * FROM jsonb_to_recordset(CAST(:services AS jsonb)) AS s
 (id text,revision int,url text,provider text,auth text[],name text,purpose text,terms text[],pins jsonb)
),
accounts AS (
 SELECT a.id::text AS id, a.name,a.revision,a.updated_at,e->>'account' AS account,
        e->>'url' AS url,s.name AS origin,s.purpose,
        ARRAY(SELECT jsonb_array_elements_text(e->'terms')) || s.terms AS terms,
        CASE WHEN s.id IS NULL AND a.status!='disconnected' THEN 'disabled' ELSE a.status END AS status,
        s.id IS NULL OR COALESCE(r.pending OR r.failed OR cardinality(r.held)>0,false) AS notice,
        CASE WHEN a.status='active' AND NOT COALESCE(r.failed,false) THEN
           (SELECT jsonb_object_agg(p.key,p.value) FROM jsonb_each(s.pins) p
             WHERE e->'pins'->>p.key=p.value->>'digest'
               AND (e->>'location') IS NOT DISTINCT FROM (p.value->>'location')
               AND (e->>'paired')::boolean=(p.value->>'location' IS NOT NULL)
               AND NOT p.key=ANY(COALESCE(r.held,'{}'::text[])))
        END AS enabled
 FROM workbench_capability_assets a CROSS JOIN LATERAL (SELECT a.catalog_entry) AS x(e)
 LEFT JOIN services s ON s.id=e->>'service' AND s.url=e->>'url'
   AND s.revision=(e->>'revision')::int AND e->>'auth'=ANY(s.auth)
   AND s.provider IS NOT DISTINCT FROM (e->>'provider')
 LEFT JOIN LATERAL (
    SELECT d.connection_revision,z.publication_revision,z.held,
           bool_or(z.notice_at IS NOT NULL AND z.received_at IS NULL) OVER () pending,
           d.status IN ('incomplete','stale','unknown') OR
             (d.status='fetching' AND d.started_at<statement_timestamp()-interval '2 minutes') failed
    FROM workbench_mcp_discoveries d JOIN workbench_mcp_refreshes z ON z.discovery_id=d.id
    WHERE d.connection_id=a.id AND d.owner_actor_id=:owner AND d.scope='personal'
    ORDER BY d.started_at DESC,d.id DESC LIMIT 1
 ) r ON COALESCE(r.publication_revision,r.connection_revision)=a.revision
 WHERE a.owner_actor_id=:owner AND a.kind='connection' AND a.catalog_entry IS NOT NULL
)
"""
_MCP = """
SELECT jsonb_build_object('kind','mcp','id',id,'name',name,'revision',revision,'changed_at',updated_at,
 'account',account,'origin',origin,'purpose',coalesce(purpose,''),
 'status',CASE WHEN status='active' AND enabled IS NULL THEN 'no_operations' ELSE status END,
 'attention',notice OR status IN ('disconnected','reauth_required') OR (status='active' AND enabled IS NULL)),
 terms,enabled::text FROM accounts
"""
_SKILL = """
SELECT jsonb_build_object('kind','skill','id',a.id,'revision',a.revision,'name',e->>'title',
  'changed_at',greatest(a.updated_at,i.updated_at),'version',e->>'version','purpose',e->>'purpose',
  'origin',label,'status',CASE WHEN missing THEN 'missing_dependency' ELSE a.status END,
  'has_update',updated,'attention',updated OR missing OR a.status='reauth_required'),
  ARRAY(SELECT jsonb_array_elements_text(e->'terms')) || lower(label), NULL::text
FROM workbench_capability_assets a JOIN workbench_skill_installations i ON i.current_id=a.id
CROSS JOIN LATERAL (SELECT a.catalog_entry) AS x(e)
CROSS JOIN LATERAL (SELECT
  COALESCE(e->>'origin',CAST(:labels AS jsonb)->>(e->>'imported'),:unknown) AS label,
  COALESCE(i.tracking AND a.status='active' AND i.check_issue IS NULL AND i.observed_digest<>e->>'sha',false)
  OR COALESCE((CAST(:releases AS jsonb)->>(e#>>'{platform,slug}'))::int > (e#>>'{platform,release}')::int,false) AS updated,
  a.status='active' AND EXISTS (
     SELECT FROM jsonb_array_elements(e->'needs') n WHERE NOT EXISTS (
        SELECT FROM accounts c WHERE c.url=n->>'url' AND c.enabled ? (n->>'name')
          AND (n->>'connection_id' IS NULL OR c.id=n->>'connection_id')
          AND (n->>'descriptor_digest' IS NULL OR c.enabled->(n->>'name')->>'digest'=n->>'descriptor_digest')
     )
  ) AS missing
) v
WHERE a.owner_actor_id=:owner AND a.kind='skill' AND a.status<>'disconnected' AND a.catalog_entry IS NOT NULL
"""

_PROGRAM = f"""
SELECT jsonb_build_object('kind','program','id',s.source_id,'name',s.name,'version',s.version::text,
 'revision',s.version,'status',state,'purpose',left(coalesce(s.program_contract->>'purpose',''),1000),
 'origin',CAST(:created AS text),'changed_at',greatest(s.registered_at,s.withdrawn_at,s.control_changed_at,s.erased_at,choice.decided_at),
 'version_count',g.cnt,'recommended_version',g.recommended,'program_callers',g.callers,
 'attention',state IN ('disabled','withdrawn','deleting','missing_contract') OR EXISTS (
       SELECT FROM workbench_program_changes c JOIN workbench_program_notices n USING(owner_actor_id,operation_id)
       WHERE c.owner_actor_id=s.owner_actor_id AND c.source_id=s.source_id AND n.seen_at IS NULL)),
 idx.terms || lower(:created),NULL::text
FROM workbench_program_search idx
CROSS JOIN LATERAL (
    SELECT name,source_id,version,owner_actor_id,program_contract,registered_at,withdrawn_at,
           control_changed_at,erased_at,disabled_at,deletion_id
    FROM workbench_registry_sources source
    WHERE source.owner_actor_id=idx.owner_actor_id AND source.source_id=idx.source_id
      AND source.version=idx.version AND source.kind='script'
    LIMIT 1
) s
{LATEST_CHOICE}
CROSS JOIN LATERAL (
 SELECT count(*) cnt,
        max(s.version) FILTER(WHERE {RECOMMENDED}) AS recommended,
        CASE WHEN count(DISTINCT COALESCE(s.program_contract->>'caller_limit','both'))
                    FILTER(WHERE s.program_contract IS NOT NULL)>1 THEN 'varies'
             ELSE min(COALESCE(s.program_contract->>'caller_limit','both'))
                    FILTER(WHERE s.program_contract IS NOT NULL) END AS callers
 FROM workbench_registry_sources s
 WHERE s.owner_actor_id=idx.owner_actor_id AND s.source_id=idx.source_id AND s.kind='script'
) g
CROSS JOIN LATERAL (SELECT CASE WHEN s.program_contract IS NULL AND s.withdrawn_at IS NULL AND s.disabled_at IS NULL
      THEN 'missing_contract' ELSE {PROGRAM_STATE} END) v(state)
WHERE idx.owner_actor_id=:owner
  AND (:term='' OR strpos(lower(:created),:term)>0 OR EXISTS(SELECT FROM unnest(idx.terms) t WHERE strpos(t,:term)>0))
  AND (CAST(:asset AS text) IS NULL OR idx.source_id=CAST(CAST(:asset AS text) AS uuid))
"""

_EXTRA = """
SELECT item,terms,proof FROM jsonb_to_recordset(CAST(:extra AS jsonb)) AS t(item jsonb, terms text[],proof text)
"""


def statement(kind):
    parts = [_EXTRA]
    if kind in (None, "mcp"):
        parts.append(_MCP)
    if kind in (None, "skill"):
        parts.append(_SKILL)
    if kind in (None, "program"):
        parts.append(_PROGRAM)
    union = " UNION ALL ".join(parts)
    preamble = _CONNECTIONS + "," if kind != "program" else ""
    # Two bounded passes over the same snapshot. Avoid retaining full matching
    # rows for a window count, or concatenating all rows into a cursor token.
    return f"""WITH {preamble} catalog(item,terms,proof) AS NOT MATERIALIZED ({union}),
       hits AS NOT MATERIALIZED (
       SELECT item, :term=ANY(terms) AS exact,proof FROM catalog
       WHERE (CAST(:asset AS text) IS NULL OR item->>'id'=CAST(:asset AS text))
         AND (NOT :attention OR (item->>'attention')::boolean)
         AND (:term='' OR EXISTS (SELECT FROM unnest(terms) t WHERE strpos(t,:term)>0))
    ), summary AS (
       SELECT count(*) total,bit_xor(hashtextextended(row(item,proof)::text,17)) h1,
          bit_xor(hashtextextended(row(item,proof)::text,89)) h2 FROM hits
    ), page AS (
       SELECT item FROM hits ORDER BY exact DESC,(item->>'attention')::boolean DESC,
         (item->>'changed_at')::timestamptz DESC NULLS LAST,item->>'kind',item->>'id'
       LIMIT :size OFFSET :offset
    ) SELECT total,h1,h2,ARRAY(SELECT item FROM page) items FROM summary"""


class CatalogSearch:
    session: AsyncSession
    default_catalog: OperationCatalog

    async def _installed(self, owner, operations):
        from app.infrastructure.workbench.mcp_deployments import personal_services
        from app.infrastructure.workbench.mcp_rules import admitted

        directory = await personal_services(self.session, owner, installed_only=True)
        self.default_catalog.replace(await admitted(self.session, directory))
        policies = {s.url: {} for s in directory.values()}
        for op in operations.listing_operations(set(policies)):
            if op.agent_approved:
                policies[op.service_url][op.tool_name] = dict(
                    digest=op.descriptor_digest,
                    location=op.local.location if op.local else None,
                    basis=op.policy_digest,
                )
        return [
            dict(
                id=str(s.service_id),
                url=s.url,
                name=s.name,
                purpose=s.purpose,
                revision=s.revision,
                provider=s.provider_id,
                auth=s.authentication,
                terms=[fold(s.name), fold(s.purpose)],
                pins=policies[s.url],
            )
            for s in directory.values()
        ]

    async def resource_page(
        self,
        owner: str,
        query: ResourceSearch,
        operations: OperationCatalog,
        releases: dict[str, int],
        extra: list[tuple[Resource, Any]],
    ) -> tuple[list[Resource], int, tuple[int | None, int | None]]:
        zh = query.locale == "zh-CN"
        labels = (
            {
                "platform": "平台提供",
                "written": "本人编写",
                "markdown": "Markdown 文件",
                "zip": "ZIP 包",
            }
            if zh
            else {
                "platform": "Platform",
                "written": "Written by me",
                "markdown": "Markdown file",
                "zip": "ZIP archive",
            }
        )
        extras = [
            dict(
                item=item.model_dump(mode="json"),
                terms=[fold(v) for v in (item.name, item.purpose, item.origin) if v],
                proof=json.dumps(proof),
            )
            for item, proof in extra
            if query.kind in (None, item.kind)
        ]
        services = (
            await self._installed(owner, operations) if query.kind != "program" else []
        )
        values = dict(
            services=json.dumps(services),
            owner=owner,
            term=fold(query.term),
            asset=str(query.asset_id) if query.asset_id else None,
            attention=query.attention,
            size=query.limit,
            offset=(query.page - 1) * query.limit,
            extra=json.dumps(extras),
            labels=json.dumps(labels),
            unknown="来源待核" if zh else "Source unverified",
            releases=json.dumps(releases),
            created="本人创建" if zh else "Created by me",
        )
        result = (await self.session.execute(text(statement(query.kind)), values)).one()
        return (
            [Resource.model_validate(item) for item in result.items],
            result.total,
            (result.h1, result.h2),
        )
