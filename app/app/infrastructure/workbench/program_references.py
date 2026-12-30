"""Reverse joins on owner-visible references, excluding code and session content."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.method_capabilities import ProgramPin
from app.domain.workbench.program_references import StoredReference
from app.infrastructure.workbench.owner_visibility import hidden_session

# Traverse only the current owner's frozen graph. UNION closes a cycle and
# collapses duplicate paths through the same tool revision. Never expose
# another author's method, a trial session or a disconnected installation.
_REFERENCES = (
    """
    WITH RECURSIVE methods AS (
        SELECT m.method_id AS id, m.version, m.digest,
               m.document->'reference' AS ref,
               m.document#>'{validation,dependencies}' AS dependencies,
               m.document#>'{draft,source}' AS source,
               m.document#>>'{draft,definition,procedure,kind}' AS kind,
               left(m.document#>>'{draft,definition,capability_declaration,title}',160) AS title
        FROM workbench_formal_methods m
        WHERE m.owner_actor_id=:owner AND m.caller='knowlab'
          AND m.document->'reference'=jsonb_build_object(
              'method_id',m.method_id,'version',m.version,'digest',m.digest)
    ), chain AS (
        SELECT m.id,m.title,m.version,m.ref, 'tool'::text AS kind,
               m.id AS tool_id,m.title AS tool_title,m.version AS tool_version
        FROM methods m WHERE m.kind='direct' AND m.source @> CAST(:source AS jsonb)
        UNION
        SELECT e.id,e.title,e.version,e.ref,'expert',c.tool_id,c.tool_title,c.tool_version
        FROM methods e JOIN chain c ON e.dependencies @> jsonb_build_array(c.ref)
        WHERE e.kind='orchestration'
    ), editions AS (
        SELECT a.id,coalesce(nullif(a.detail->>'display_name',''),a.name) AS title,
               a.detail->>'version' AS version,
               (SELECT jsonb_agg(jsonb_build_object(
                     'entry',CASE WHEN item ? 'trigger' THEN item->>'entry' END,
                     'trigger',item->>'trigger','purpose',item->>'purpose') ORDER BY ordinal)
                 FROM jsonb_array_elements(a.detail->'program_requirements') WITH ORDINALITY r(item,ordinal)
                 WHERE item @> CAST(:program AS jsonb)) AS skill_uses,
               i.current_id=a.id AND a.status='active' AS current_skill
        FROM workbench_skill_versions v
        JOIN workbench_skill_installations i ON i.id=v.installation_id
        JOIN workbench_capability_assets a ON a.id=v.asset_id
        JOIN workbench_capability_assets root ON root.id=i.id
        WHERE a.owner_actor_id=:owner AND root.owner_actor_id=:owner
          AND a.kind='skill' AND root.kind='skill'
          AND a.status<>'disconnected' AND root.status<>'disconnected'
          AND a.detail->'program_requirements' @> jsonb_build_array(CAST(:program AS jsonb))
    ), linked AS (
        SELECT DISTINCT id,title,version::text,kind,ref FROM chain
        UNION ALL
        SELECT id,title,version,'skill',NULL FROM editions
    ), uses AS (
        SELECT kind,id,title,version::text,
               CASE WHEN kind='expert' THEN tool_id END AS via_id,
               CASE WHEN kind='expert' THEN 'tool' END AS via_kind,
               CASE WHEN kind='expert' THEN tool_title END AS via,
               CASE WHEN kind='expert' THEN tool_version::text END AS via_version,
               false AS current_skill,NULL::text AS session_kind,NULL::uuid AS project_id,
               NULL::text AS program_scope
        FROM chain
        UNION ALL
        SELECT 'skill',id,title,version,NULL,NULL,NULL,NULL,current_skill,NULL,NULL,NULL FROM editions
        UNION ALL
        SELECT 'session',s.id,left(coalesce(s.title,''),160),NULL,
            p.id,p.kind,p.title,p.version,false,s.kind,s.project_id,p.program_scope
        FROM workbench_capability_selections c
        JOIN workbench_sessions s ON s.id=c.session_id
        JOIN LATERAL (
            SELECT id,kind,title,version,NULL::text AS program_scope FROM linked l
            WHERE CASE WHEN l.kind='skill' THEN jsonb_exists(c.detail->'skills',l.id::text)
                ELSE c.detail->'formal_methods' @> jsonb_build_array(l.ref) END
            UNION ALL
            SELECT NULL,NULL,NULL,NULL,chosen->>'scope'
            FROM (
                SELECT jsonb_array_elements(c.detail->'programs') AS chosen
                UNION
                -- Once acknowledged, a one-turn choice lives solely in the
                -- active runtime until completion or an intervening edit.
                SELECT jsonb_array_elements(c.runtime->'programs')
                WHERE c.runtime->>'status'='applied'
                  AND c.runtime->>'selection_revision'=c.revision::text
            ) live
            WHERE chosen @> CAST(:program AS jsonb)
        ) p ON true
        WHERE c.owner_actor_id=:owner AND s.owner_actor_id=:owner
          AND s.archived_at IS NULL AND s.wheel='user' AND s.kind IN ('chat','work')
          AND NOT """
    + hidden_session("s")
    + """
          AND (s.project_id IS NULL OR EXISTS (
            SELECT FROM workbench_projects project
            WHERE project.id=s.project_id AND project.owner_actor_id=:owner
              AND project.purpose<>'knowlab-test'))
    )
    SELECT u.*,coalesce(e.skill_uses,'[]'::jsonb) AS skill_uses
      FROM uses u LEFT JOIN editions e ON u.kind='skill' AND u.id=e.id
     ORDER BY u.kind,u.id,u.version,u.via_kind,u.via_id,u.via_version
"""
)


class ProgramReferenceRepository:
    session: AsyncSession

    async def program_checks(
        self,
        owner: str,
        subject: str,
        request_id: UUID,
        method_id: UUID,
        workdraft_id: UUID,
        after: UUID | None,
    ) -> Sequence[Mapping[str, Any]]:
        # Scope both sides of the cursor, including when an author has several
        # tools in one incubation. A governance-only check has no test run.
        rows = await self.session.execute(
            text("""
            WITH scoped AS NOT MATERIALIZED (
                SELECT v.run_id,v.created_at,v.request,v.result,v.request_digest
                FROM workbench_formal_validations v
                WHERE v.owner_actor_id=:owner AND v.caller='knowlab'
                  AND v.request_id=:request_id
                  AND v.request->>'owner_subject'=:subject
                  AND v.request->>'method_id'=:method
                  AND v.request->>'workdraft_id'=:draft
                  AND v.request#>>'{draft,source,kind}'='registered_script'
            ), page AS (
                SELECT * FROM scoped
                WHERE CAST(:after AS uuid) IS NULL OR
                  (created_at,run_id) < (SELECT created_at,run_id FROM scoped WHERE run_id=:after)
                ORDER BY created_at DESC,run_id DESC LIMIT 9
            )
            SELECT p.*,r.request AS trial,r.digest AS trial_digest
            FROM page p LEFT JOIN workbench_test_runs r
              ON r.run_id=p.run_id::text AND r.caller='knowlab' AND r.owner_subject=:subject
            ORDER BY p.created_at DESC,p.run_id DESC
        """),
            dict(
                owner=owner,
                subject=subject,
                request_id=request_id,
                method=str(method_id),
                draft=str(workdraft_id),
                after=after,
            ),
        )
        return [dict(row) for row in rows.mappings()]

    async def program_references(
        self, owner: str, target: ProgramPin
    ) -> list[StoredReference]:
        rows = await self.session.execute(
            text(_REFERENCES),
            {
                "owner": owner,
                "source": json.dumps(
                    dict(
                        kind="registered_script",
                        source=str(target.source_id),
                        version=str(target.version),
                        digest=target.digest,
                    )
                ),
                "program": target.model_dump_json(),
            },
        )
        return [StoredReference.model_validate(row) for row in rows.mappings()]
