"""One owner, one source request and one authoritative maintenance result."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import NotFound, StaleStateVersion


class ResourceHandoffRepository:
    session: AsyncSession

    async def handoff_context(self, owner, sid):
        result = await self.session.execute(
            text("""
            SELECT s.state_version,s.wheel,s.active_task_id,s.agent_target,c.revision,
              (SELECT t.command_id FROM workbench_turn_requests t
               WHERE t.owner_actor_id=:owner AND t.session_id=s.id ORDER BY cursor DESC LIMIT 1) AS original_turn
            FROM workbench_sessions s LEFT JOIN workbench_capability_selections c
              ON c.owner_actor_id=:owner AND c.session_id=s.id
            WHERE s.id=:sid AND s.owner_actor_id=:owner AND s.archived_at IS NULL
        """),
            {"owner": owner, "sid": sid},
        )
        row = result.mappings().first()
        if not row:
            raise NotFound("Original conversation not found")
        return dict(row)

    async def handoff_operation(self, owner, operation):
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,119))"),
            {"key": f"{owner}:{operation}"},
        )
        row = (
            (
                await self.session.execute(
                    text("""
            SELECT * FROM workbench_resource_handoffs WHERE owner_actor_id=:owner AND operation_id=:op
        """),
                    {"owner": owner, "op": operation},
                )
            )
            .mappings()
            .first()
        )

        return dict(row) if row else None

    async def insert_handoff(self, values):
        row = (
            (
                await self.session.execute(
                    text("""
          INSERT INTO workbench_resource_handoffs
            (owner_actor_id,operation_id,request_digest,kind,session_id,task_id,request_id,need_id,basis_digest)
          VALUES (:owner,:operation_id,:request_digest,:kind,:session_id,:task_id,:request_id,:need_id,:basis_digest)
          RETURNING *
        """),
                    values,
                )
            )
            .mappings()
            .one()
        )

        return dict(row)

    async def resource_handoff(self, owner, reference, *, lock=False):
        row = (
            (
                await self.session.execute(
                    text(
                        """
            SELECT h.*,(SELECT s.operation_id FROM workbench_mcp_setups s
                WHERE s.owner_actor_id=h.owner_actor_id AND s.handoff_id=h.reference AND s.auth='oauth'
                ORDER BY s.started_at DESC,s.operation_id DESC LIMIT 1) AS authorization_id
            FROM workbench_resource_handoffs h WHERE owner_actor_id=:owner AND reference=:reference
        """
                        + (" FOR UPDATE" if lock else "")
                    ),
                    {"owner": owner, "reference": reference},
                )
            )
            .mappings()
            .first()
        )
        if not row:
            raise NotFound("Resource handoff not found")
        return dict(row)

    async def advance_handoff(self, owner, reference, expected, status, asset=None):
        if reference is None:
            return
        row = await self.session.execute(
            text("""
            UPDATE workbench_resource_handoffs SET status=:status, result_revision=result_revision+1,
                   asset_id=:asset_id,asset_revision=:asset_revision
            WHERE owner_actor_id=:owner AND reference=:reference AND status=:expected
            RETURNING reference
        """),
            {
                "owner": owner,
                "reference": reference,
                "expected": expected,
                "status": status,
                "asset_id": asset["id"] if asset else None,
                "asset_revision": asset["revision"] if asset else None,
            },
        )
        if not row.first():
            raise StaleStateVersion("Maintenance already handled. Check its receipt.")
