"""Owner-scoped directory read. Authorization, totals and the page use the same statement."""

from __future__ import annotations

import json
from dataclasses import asdict

from pydantic import JsonValue
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.resource_catalog import (
    Kind,
    LicensedEntry,
    Resource,
    ResourcePlan,
    ResourceQuery,
    ResourceRows,
    ResourceSearch,
    ResourceTarget,
)
from app.domain.workbench.tool_operations import OperationCatalog
from app.infrastructure.workbench.catalog_entries import fold
from app.infrastructure.workbench.operation_labels import VISIBLE_LABEL
from app.infrastructure.workbench.program_controls import PROGRAM_STATE
from app.infrastructure.workbench.program_recommendations import (
    LATEST_CHOICE,
    RECOMMENDED,
)
from app.infrastructure.workbench.resource_specialties import ResourceSpecialties

# Reads only connection pins and the approval summaries for installed services.
# The view is for discovery. It is never a proof accepted at dispatch.
_CONNECTIONS = """
services AS (
 SELECT * FROM jsonb_to_recordset(CAST(:services AS jsonb)) AS s
 (id text,environment text,revision int,url text,provider text,auth text[],name text,purpose text,terms text[],pins jsonb,public_id uuid)
),
accounts AS (
 SELECT a.id::text AS id, a.name,a.revision,a.updated_at,e->>'account' AS account,
        e->>'url' AS url,s.name AS origin,s.purpose,s.id AS service,s.environment,s.revision AS public_revision,s.public_id,
        a.detail#>>'{oauth,protocol}' IS DISTINCT FROM 'a2a' AS local_labels,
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
_MCP = (
    """
SELECT jsonb_build_object('kind','mcp','id',a.id,'name',a.name,'revision',a.revision,'changed_at',a.updated_at,
 'account',a.account,'origin',a.origin,'purpose',coalesce(a.purpose,''),
 'status',CASE WHEN a.status='active' AND a.enabled IS NULL THEN 'no_operations' ELSE a.status END,
 'attention',a.notice OR a.status IN ('disconnected','reauth_required') OR (a.status='active' AND a.enabled IS NULL)),
 a.terms,a.enabled::text,
 CASE WHEN p.key IS NOT NULL THEN jsonb_build_object('entry',p.key,
    'revision',a.revision,'basis',p.value->>'basis',
    'public',jsonb_build_array(a.service,a.public_revision,p.value->>'digest'),
    'evidence',jsonb_build_object('name',p.key,'purpose',d.descriptor->>'description',
       'input',d.descriptor#>>'{inputSchema,title}','output',d.descriptor#>>'{outputSchema,title}',
       'agent_name',CASE WHEN wording.source='model' THEN wording.title END,
       'agent_purpose',CASE WHEN wording.source='model' THEN wording.purpose END),
    'purpose',left(coalesce(d.descriptor->>'description',''),1000)) END
FROM accounts a LEFT JOIN LATERAL jsonb_each(a.enabled) p ON true
LEFT JOIN workbench_mcp_contracts d ON d.service_id=a.service::uuid AND d.environment=a.environment
 AND d.native_name=p.key AND d.descriptor_digest=p.value->>'digest'
LEFT JOIN LATERAL (
    SELECT a.service::uuid AS service_id,a.environment,p.key AS native_name,
           p.value->>'digest' AS descriptor_digest,a.public_id,a.id::uuid AS account
) x ON p.key IS NOT NULL AND a.local_labels
"""
    + VISIBLE_LABEL
)
_SKILL = """
SELECT jsonb_build_object('kind','skill','id',a.id,'revision',a.revision,'name',e->>'title',
  'changed_at',greatest(a.updated_at,i.updated_at),'version',e->>'version','purpose',e->>'purpose',
  'origin',label,'status',CASE WHEN missing THEN 'missing_dependency' ELSE a.status END,
  'has_update',updated,'attention',updated OR missing OR a.status='reauth_required'),
  ARRAY(SELECT jsonb_array_elements_text(e->'terms')) || lower(label), NULL::text,
  CASE WHEN a.status='active' AND e->>'sha' IS NOT NULL THEN
    jsonb_build_object('entry','skill','revision',a.revision,'basis',e->>'sha','purpose',e->>'purpose',
       'evidence',jsonb_build_object('name',e->>'title','purpose',a.detail->>'description'),
       'public',CASE WHEN e->>'imported'='platform' THEN
         jsonb_build_array(e->'platform'->>'slug',e->'platform'->>'release',e->'platform'->>'sha256') END) END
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

PROGRAM_UNIT = """jsonb_build_object('entry',
          CASE WHEN jsonb_array_length(coalesce(c->'alternatives','[]'))=0 THEN e->>'path'
               WHEN e->>'kind'='function' THEN 'function:' || (e->>'name') ELSE e->>'kind' END,
          'revision',r.version,'basis',r.digest,'purpose',c->>'purpose',
          'evidence',CASE WHEN jsonb_array_length(coalesce(c->'alternatives','[]'))=0
          THEN jsonb_build_object('name',r.name,'purpose',c->>'purpose',
              'input',c#>>'{input_schema,title}','output',c#>>'{output_schema,title}') ELSE '{}'::jsonb END)"""
PROGRAM_ENTRIES = """CROSS JOIN LATERAL jsonb_array_elements(jsonb_build_array(c->'entrypoint') || coalesce(c->'alternatives','[]')) t(e)"""

_PROGRAM = f"""
SELECT jsonb_build_object('kind','program','id',s.source_id,'name',s.name,'version',s.version::text,
 'revision',s.version,'status',state,'purpose',left(coalesce(s.program_contract->>'purpose',''),1000),
 'origin',CAST(:created AS text),'changed_at',greatest(s.registered_at,s.withdrawn_at,s.control_changed_at,s.erased_at,choice.decided_at),
 'version_count',g.cnt,'recommended_version',g.recommended,'program_callers',g.callers,
 'attention',state IN ('disabled','withdrawn','deleting','missing_contract') OR EXISTS (
       SELECT FROM workbench_program_changes c JOIN workbench_program_notices n USING(owner_actor_id,operation_id)
       WHERE c.owner_actor_id=s.owner_actor_id AND c.source_id=s.source_id AND n.seen_at IS NULL)),
 -- Only the name belongs to the whole source. The indexed purpose belongs to the latest version.
 (CASE WHEN (u.unit->>'revision')::int <> idx.version THEN idx.terms[1:1] ELSE idx.terms END)
   || lower(:created),NULL::text,u.unit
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
LEFT JOIN LATERAL (
    SELECT {PROGRAM_UNIT} AS unit
    FROM workbench_registry_sources r CROSS JOIN LATERAL (SELECT r.program_contract) x(c)
    {PROGRAM_ENTRIES}
    WHERE r.owner_actor_id=idx.owner_actor_id AND r.source_id=idx.source_id AND r.kind='script'
      AND c IS NOT NULL AND r.disabled_at IS NULL AND r.withdrawn_at IS NULL AND r.deletion_id IS NULL
) u ON true
WHERE idx.owner_actor_id=:owner
  AND (CAST(:asset AS text) IS NULL OR idx.source_id=CAST(CAST(:asset AS text) AS uuid))
"""

_EXTRA = """
SELECT item,terms || coalesce(e->>'term',''),e->>'license',(e-'license'-'term'-'release') ||
        jsonb_build_object('public',jsonb_build_array(item->>'id',e->>'revision',e->>'release'))
 FROM jsonb_to_recordset(CAST(:extra AS jsonb)) AS t(item jsonb,terms text[],e jsonb)
"""


# References can only narrow the already authorized units. Never trust browser counts.
MATCHES = """
    published AS MATERIALIZED (SELECT CAST(:advice AS jsonb) AS paths),
    candidates AS MATERIALIZED (
       SELECT * FROM jsonb_to_recordset(CAST(:within AS jsonb))
       AS c(kind text, asset_id text, revision int, entry text)
    ), choices AS (
        SELECT * FROM jsonb_to_recordset(CAST(:choices AS jsonb))
          AS c(services text[],specialties text[],unclassified boolean)
    ), visible AS NOT MATERIALIZED (
       SELECT item,proof, :term<>'' AND (:term=ANY(terms) OR lower(seed->>'entry')=:term) AS exact,
          seed->'public' AS shared,seed->'evidence' AS evidence,seed-'basis'-'public'-'evidence' || jsonb_build_object('definition',
            encode(sha256(convert_to(jsonb_build_array(item->>'kind',item->>'id',seed->>'entry',
               CASE WHEN item->>'kind'='program' THEN seed->>'revision' END,seed->>'basis')::text,'UTF8')),'hex')) AS unit
       FROM catalog WHERE (CAST(:asset AS text) IS NULL OR item->>'id'=CAST(:asset AS text))
         AND (CAST(:entry AS text) IS NULL OR (seed->>'entry'=:entry AND (seed->>'revision')::int=:version))
         AND (NOT :attention OR (item->>'attention')::boolean)
         AND (NOT :units OR seed IS NOT NULL)
         AND (CAST(:within AS jsonb) IS NULL OR EXISTS(
            SELECT FROM candidates b WHERE b.kind=item->>'kind' AND b.asset_id=item->>'id'
              AND b.revision=(seed->>'revision')::int AND (b.entry IS NULL OR b.entry=seed->>'entry')
         ))
         AND (:term='' OR EXISTS (SELECT FROM unnest(terms) t WHERE strpos(t,:term)>0)
           OR strpos(lower(seed->>'entry'),:term)>0 OR strpos(lower(seed->>'purpose'),:term)>0)
    ), hits AS (
       SELECT item,proof,coalesce(exact,false) exact,unit||jsonb_build_object(
          'classification',to_jsonb(a),'public_classification',to_jsonb(h),'suggestion',hint.value) AS u
       FROM visible
       LEFT JOIN LATERAL (
           SELECT operation,revision,classification_revision,affiliations,paths FROM workbench_resource_specialties
           WHERE owner_actor_id=:owner AND kind=item->>'kind'
             AND asset_id=(CASE WHEN unit IS NOT NULL THEN item->>'id' END)::uuid
             AND entry=unit->>'entry' AND definition=unit->>'definition'
           ORDER BY revision DESC LIMIT 1
       ) a ON unit IS NOT NULL
       LEFT JOIN LATERAL (
           SELECT revision,classification_revision,affiliations,paths FROM workbench_public_specialties
           WHERE kind=item->>'kind' AND source=shared->>0 AND entry=unit->>'entry'
             AND asset_revision=(shared->>1)::int AND definition=shared->>2
           ORDER BY revision DESC LIMIT 1
       ) h ON shared IS NOT NULL
       LEFT JOIN LATERAL (
           SELECT paths->m.path || jsonb_build_object('source',m.source) AS value
           FROM published CROSS JOIN LATERAL (
               SELECT min(e.value) AS path,min(e.key) AS source
               FROM jsonb_each_text(evidence) AS e
               WHERE a.revision IS NULL AND h.revision IS NULL AND paths ? e.value
               HAVING min(e.value)=max(e.value)
           ) m
           WHERE jsonb_typeof(paths->m.path)='object'
       ) hint ON true
       CROSS JOIN LATERAL (SELECT coalesce(a.affiliations,h.affiliations,hint.value->'affiliations')) chosen(groups)
       WHERE NOT EXISTS(SELECT FROM choices) OR (unit IS NOT NULL AND EXISTS(
          SELECT FROM choices c WHERE CASE WHEN c.unclassified THEN
            chosen.groups IS NULL OR chosen.groups=jsonb_build_object()
          ELSE EXISTS (
            SELECT FROM jsonb_each(chosen.groups) g
            WHERE (cardinality(c.services)=0 OR g.key=ANY(c.services))
              AND (cardinality(c.specialties)=0 OR g.value ?| c.specialties)
          ) END))
    )"""


def match_parameters(
    owner: str,
    query: ResourceQuery,
    plan: ResourcePlan | None,
    target: ResourceTarget | None = None,
) -> dict[str, str | bool | int | None]:
    choices = json.dumps(
        [
            dict(
                services=sorted(c.services),
                specialties=sorted(c.specialties),
                unclassified=c.unclassified,
            )
            for c in plan.condition.alternatives
        ]
        if plan and plan.condition
        else []
    )

    scope = query if isinstance(query, ResourceSearch) else None
    return dict(
        owner=owner,
        choices=choices,
        advice=json.dumps(
            {
                k: v.model_dump(mode="json") if v else None
                for k, v in plan.paths().items()
            }
            if plan
            else {}
        ),
        within=json.dumps([r.model_dump(mode="json") for r in scope.within])
        if scope and scope.within
        else None,
        term=fold(query.term),
        units=scope is None or scope.view == "units",
        asset=str(scope.asset_id) if scope and scope.asset_id else None,
        attention=scope.attention if scope else False,
        entry=target.entry if target else None,
        version=target.revision if target else None,
    )


def statement(kind: Kind | None) -> str:
    parts = [_EXTRA]
    if kind in (None, "mcp"):
        parts.append(_MCP)
    if kind in (None, "skill"):
        parts.append(_SKILL)
    if kind in (None, "program"):
        parts.append(_PROGRAM)
    union = " UNION ALL ".join(parts)
    preamble = _CONNECTIONS + "," if kind != "program" else ""
    # Only the current owner's exact, visible units can join a classification.
    # Group after matching. A sibling operation cannot supply the second half of a condition.
    return f"""WITH {preamble} catalog(item,terms,proof,seed) AS NOT MATERIALIZED ({union}),
    {MATCHES}, summary AS (
       SELECT count(DISTINCT (item->>'kind',item->>'id')) sources,count(u) units,
          count(u) FILTER(WHERE item->>'kind'='skill') skills,
          bit_xor(hashtextextended(row(item,proof,u)::text,17)) h1,
          bit_xor(hashtextextended(row(item,proof,u)::text,89)) h2 FROM hits
    ), page AS (
       SELECT item || jsonb_build_object('suggested',suggested) ||
              CASE WHEN :units THEN jsonb_build_object('unit',u) ELSE jsonb_build_object() END AS display
       FROM (SELECT item, CASE WHEN :units THEN u END AS u,bool_or(exact) AS exact,
                    bool_and(u->>'suggestion' IS NOT NULL) AND EXISTS(SELECT FROM choices) AS suggested
             FROM hits GROUP BY item,CASE WHEN :units THEN u END) grouped
       ORDER BY exact DESC,(item->>'attention')::boolean DESC,
         (item->>'changed_at')::timestamptz DESC NULLS LAST,item->>'kind',item->>'id',
         (u->>'revision')::int DESC,u->>'entry'
       LIMIT :size OFFSET :offset
    ) SELECT sources,units,skills,h1,h2,ARRAY(SELECT display FROM page) items FROM summary"""


class CatalogSearch(ResourceSpecialties):
    session: AsyncSession
    default_catalog: OperationCatalog

    async def _installed(
        self, owner: str, operations: OperationCatalog, lock: bool
    ) -> list[dict[str, JsonValue]]:
        from app.infrastructure.workbench.mcp_deployments import personal_services
        from app.infrastructure.workbench.mcp_discovery import public_listings
        from app.infrastructure.workbench.mcp_rules import admitted

        directory = await personal_services(
            self.session, owner, installed_only=True, lock=lock
        )
        self.default_catalog.replace(await admitted(self.session, directory))
        listings = await public_listings(self.session, list(directory.values()))
        policies: dict[str, dict[str, JsonValue]] = {
            s.url: {} for s in directory.values()
        }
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
                environment=s.environment,
                url=s.url,
                name=s.name,
                purpose=s.purpose,
                revision=s.revision,
                provider=s.provider_id,
                auth=list(s.authentication),
                terms=[fold(s.name), fold(s.purpose)],
                pins=policies[s.url],
                public_id=str(ref["id"])
                if (ref := listings.get(s.service_id)) and ref["status"] == "complete"
                else None,
            )
            for s in directory.values()
        ]

    async def resource_page(
        self,
        owner: str,
        query: ResourceSearch,
        operations: OperationCatalog,
        releases: dict[str, int],
        extra: list[tuple[Resource, list[LicensedEntry]]],
        plan: ResourcePlan | None,
        target: ResourceTarget | None,
        *,
        detail: bool,
    ) -> ResourceRows:
        # Details already return all entries of one authorized source. Never lift the directory limit.
        if detail and not (
            query.kind and query.asset_id and query.view == "units" and query.page == 1
        ):
            raise ValueError("Expected one specific source")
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
                terms=[
                    fold(v)
                    for v in (item.name, None if entries else item.purpose, item.origin)
                    if v
                ],
                e=dict(**asdict(e), term=fold(e.purpose)) if e else None,
            )
            for item, entries in extra
            if query.kind in (None, item.kind)
            for e in entries or [None]
        ]
        services = (
            await self._installed(
                owner, operations, target is not None and target.kind == "mcp"
            )
            if query.kind != "program"
            else []
        )
        values = dict(
            services=json.dumps(services),
            **match_parameters(owner, query, plan, target),
            size=None if detail else query.limit,
            offset=(query.page - 1) * query.limit,
            extra=json.dumps(extras),
            labels=json.dumps(labels),
            unknown="来源待核" if zh else "Source unverified",
            releases=json.dumps(releases),
            created="本人创建" if zh else "Created by me",
        )
        result = (await self.session.execute(text(statement(query.kind)), values)).one()
        return ResourceRows(
            [Resource.model_validate(item) for item in result.items],
            result.sources,
            result.units,
            result.skills,
            (result.h1, result.h2),
        )
