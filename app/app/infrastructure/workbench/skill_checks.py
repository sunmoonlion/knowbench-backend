"""One in-flight read per public origin. Record metadata only on the selected installation."""

from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class SkillChecks:
    session: AsyncSession

    async def claim_skill_source(self):
        source = await self.session.scalar(
            text("""
           SELECT i.source_url FROM workbench_skill_installations i
           JOIN workbench_capability_assets a ON a.id=i.current_id
           WHERE i.tracking AND i.due_at<=now() AND a.status='active'
           ORDER BY i.due_at,i.id LIMIT 1
        """)
        )
        if not source:
            return []
        params = {"source": source, "claim": uuid4()}
        if not await self.session.scalar(
            text("""
          SELECT pg_try_advisory_xact_lock(hashtextextended('skill-check:'||CAST(:source AS text),0))
        """),
            params,
        ):
            return []
        rows = await self.session.execute(
            text("""
            UPDATE workbench_skill_installations i
            SET checking=:claim,due_at=clock_timestamp()+interval '3 minutes'
            FROM workbench_capability_assets a
            WHERE i.tracking AND i.source_url=:source AND a.id=i.current_id AND a.status='active'
              AND i.due_at<=clock_timestamp()
              AND NOT EXISTS (SELECT 1 FROM workbench_skill_installations p
                WHERE p.tracking AND p.source_url=:source AND p.checking IS NOT NULL AND p.due_at>clock_timestamp())
            RETURNING i.id,i.checking,i.source_url,i.revision,a.detail->'source' AS origin
        """),
            params,
        )
        return [dict(row) for row in rows.mappings()]

    async def finish_skill_check(self, row, *, issue=None, commit=None, digest=None):
        result = await self.session.scalar(
            text("""
           UPDATE workbench_skill_installations i
           SET checking=NULL,checked_at=clock_timestamp(),check_issue=:issue,
               due_at=clock_timestamp()+ CASE WHEN CAST(:issue AS text) IS NULL THEN interval '6 hours' ELSE interval '1 hour' END,
               last_success=CASE WHEN CAST(:issue AS text) IS NULL THEN clock_timestamp() ELSE last_success END,
               observed_commit=coalesce(:commit,observed_commit),observed_digest=coalesce(:digest,observed_digest)
           FROM workbench_capability_assets a
           WHERE i.id=:id AND i.tracking AND i.checking=:claim AND i.revision=:revision AND i.due_at>clock_timestamp()
             AND i.current_id=a.id AND a.status='active'
           RETURNING i.id
        """),
            dict(
                id=row["id"],
                claim=row["checking"],
                revision=row["revision"],
                issue=issue,
                commit=commit,
                digest=digest,
            ),
        )
        return result is not None
