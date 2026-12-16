"""Discard expired routing records. No entitlement is cached in them."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import NotFound


class ResourceReturnRepository:
    session: AsyncSession

    async def save_resource_return(self, values):
        # Only navigation from a selected record mints a reference.
        await self.session.execute(
            text("""DELETE FROM workbench_resource_returns WHERE reference IN (
            SELECT reference FROM workbench_resource_returns WHERE expires_at<=statement_timestamp()
            ORDER BY expires_at LIMIT 100 FOR UPDATE SKIP LOCKED)""")
        )
        row = await self.session.execute(
            text("""INSERT INTO workbench_resource_returns(
                actor_id,project_id,session_id,commission_id,task_id,basis,target_id,attempt_id,evidence_digest)
            VALUES (:actor_id,:project_id,:session_id,:commission_id,:task_id,:basis,:target_id,:attempt_id,:evidence_digest)
            RETURNING reference,expires_at"""),
            values,
        )
        return dict(row.mappings().one())

    async def resource_return(self, owner, reference, project, session, commission):
        result = await self.session.execute(
            text("""SELECT * FROM workbench_resource_returns
            WHERE reference=:ref AND actor_id=:owner AND project_id=:project AND session_id=:session
              AND commission_id=:commission AND expires_at>statement_timestamp()"""),
            {
                "owner": owner,
                "ref": reference,
                "session": session,
                "project": project,
                "commission": commission,
            },
        )
        row = result.mappings().one_or_none()
        if not row:
            raise NotFound("Resource return unavailable")
        return dict(row)
