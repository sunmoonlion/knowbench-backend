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
        return (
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

    async def insert_handoff(self, values):
        return (
            (
                await self.session.execute(
                    text("""
          INSERT INTO workbench_resource_handoffs
            (owner_actor_id,operation_id,request_digest,kind,session_id,task_id,request_id,basis_digest)
          VALUES (:owner,:operation_id,:request_digest,:kind,:session_id,:task_id,:request_id,:basis_digest)
          RETURNING *
        """),
                    values,
                )
            )
            .mappings()
            .one()
        )

    async def resource_handoff(self, owner, reference, *, lock=False):
        row = (
            (
                await self.session.execute(
                    text(
                        """
            SELECT * FROM workbench_resource_handoffs
             WHERE owner_actor_id=:owner AND reference=:reference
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
        return row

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

    async def claim_oauth_callback(self, owner, provider, state, context, fingerprint):
        await self.session.execute(
            text("""
           INSERT INTO workbench_oauth_receipts(state_hash,owner_actor_id,provider_id,handoff_id,locale,status,callback_digest)
           VALUES(:state,:owner,:provider,:handoff,:locale,'pending',:fingerprint)
        """),
            {
                "state": state,
                "owner": owner,
                "provider": provider,
                "handoff": context.get("handoff_id"),
                "locale": context["locale"],
                "fingerprint": fingerprint,
            },
        )

    async def oauth_receipt(self, owner, provider, state, fingerprint):
        return (
            (
                await self.session.execute(
                    text("""
          SELECT status,handoff_id,locale,asset_id FROM workbench_oauth_receipts
          WHERE owner_actor_id=:owner AND state_hash=:state AND provider_id=:provider AND callback_digest=:fingerprint
        """),
                    {
                        "state": state,
                        "owner": owner,
                        "provider": provider,
                        "fingerprint": fingerprint,
                    },
                )
            )
            .mappings()
            .first()
        )

    async def record_oauth_result(self, owner, state, status, asset=None):
        result = await self.session.execute(
            text("""
            UPDATE workbench_oauth_receipts SET status=:status,asset_id=:id,asset_revision=:revision
             WHERE owner_actor_id=:owner AND state_hash=:state AND status='pending'
             RETURNING handoff_id
        """),
            {
                "owner": owner,
                "state": state,
                "status": status,
                "id": asset["id"] if asset else None,
                "revision": asset["revision"] if asset else None,
            },
        )
        row = result.mappings().first()
        if row:
            await self.advance_handoff(
                owner, row["handoff_id"], "authorizing", status, asset
            )
        elif status != "unknown":
            raise StaleStateVersion("Authorization result already recorded")
