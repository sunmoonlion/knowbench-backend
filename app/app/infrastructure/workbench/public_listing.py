"""Query one verified public discovery, never private corrections or an account listing."""

from __future__ import annotations

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import StaleStateVersion
from app.infrastructure.workbench.operation_labels import present

_PUBLIC = """
WITH available AS (
    SELECT h.id,h.service_id,h.environment,h.count
    FROM workbench_mcp_discoveries h JOIN workbench_mcp_deployments d
      ON d.attempt=h.id AND d.service_id=h.service_id AND d.environment=h.environment
        AND h.revision=d.revision AND d.config_digest=h.config_digest
    WHERE h.id=:attempt AND h.status='complete' AND h.scope='public' AND d.status='ready'
      AND h.content_digest=:basis AND d.config_digest=:config
      AND NOT EXISTS(SELECT FROM workbench_mcp_deployments later WHERE later.service_id=d.service_id
          AND later.environment=d.environment AND later.revision>d.revision)
), members AS (
    SELECT d.native_name,d.descriptor_digest,d.public_terms,
           p.name IS NOT NULL approved,p.agent,p.direct
    FROM available a JOIN workbench_mcp_definitions d ON d.discovery_id=a.id
    LEFT JOIN jsonb_to_recordset(CAST(:policies AS jsonb)) p(name text,pin text,agent bool,direct bool)
      ON d.native_name=p.name AND d.descriptor_digest=p.pin
), hits AS NOT MATERIALIZED (
    SELECT m.*,l.* FROM members m CROSS JOIN available a
    LEFT JOIN LATERAL (
        SELECT title,purpose,category,revision,source FROM workbench_mcp_labels
        WHERE service_id=a.service_id AND environment=a.environment AND native_name=m.native_name
          AND descriptor_digest=m.descriptor_digest AND connection_id IS NULL
        ORDER BY revision DESC LIMIT 1
    ) l ON true
    WHERE :term='' OR EXISTS (
       SELECT FROM unnest(m.public_terms || ARRAY[lower(l.title),lower(l.purpose),lower(l.category)]) t
       WHERE strpos(t,:term)>0)
), page AS (
    SELECT * FROM hits ORDER BY public_terms[1] COLLATE "C",native_name COLLATE "C"
    LIMIT 10 OFFSET :offset
), totals AS (
    SELECT count(*) actual,count(*) FILTER(WHERE approved) approved_count,
       count(*) FILTER(WHERE agent) agent_count,count(*) FILTER(WHERE direct) direct_count,
       (SELECT count(*) FROM hits) total FROM members
)
SELECT a.count,t.*,p.native_name,p.descriptor_digest,p.title,p.purpose,p.category,p.revision,p.source,c.descriptor
FROM available a CROSS JOIN totals t LEFT JOIN page p ON true
LEFT JOIN workbench_mcp_contracts c ON c.service_id=a.service_id AND c.environment=a.environment
   AND c.native_name=p.native_name AND c.descriptor_digest=p.descriptor_digest
ORDER BY p.public_terms[1] COLLATE "C",p.native_name COLLATE "C"
"""


class PublicListing:
    session: AsyncSession

    async def public_operation_page(self, attempt, basis, config, policies, q, offset):
        rows = (
            (
                await self.session.execute(
                    text(_PUBLIC),
                    dict(
                        attempt=attempt,
                        basis=basis,
                        config=config,
                        policies=json.dumps(policies),
                        term=q.strip().casefold(),
                        offset=offset,
                    ),
                )
            )
            .mappings()
            .all()
        )
        if not rows or rows[0]["actual"] != rows[0]["count"]:
            raise StaleStateVersion("The public listing is incomplete")
        results = []
        for row in rows:
            if row.native_name is None:
                continue
            if (
                row.descriptor is None
                or digest(row.descriptor) != row.descriptor_digest
            ):
                raise StaleStateVersion("The operation definition changed")
            results.append(
                (row.descriptor, present(row if row.revision else None, False))
            )
        totals = {
            k: rows[0][k]
            for k in ("approved_count", "agent_count", "direct_count", "total")
        }
        return totals, results
