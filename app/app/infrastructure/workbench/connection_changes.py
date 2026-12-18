"""Persist local restrictions before any external revocation. Never persist a token here."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.connection_changes import ConnectionReceipt
from app.domain.workbench.errors import IdempotencyConflict, NotFound
from app.infrastructure.workbench.mcp_intake import one


class ConnectionRepository:
    session: AsyncSession

    async def current_connection_calls(self, owner, asset_id):
        rows = await self.session.execute(
            text("""
            SELECT id::text,status,read_scope_until>clock_timestamp() AND read_revoked_at IS NULL AS granted
            FROM workbench_calls WHERE owner_actor_id=:owner
              AND (source_asset_id=:asset OR connection_id=:asset)
              AND (status IN ('awaiting_approval','dispatching','unknown')
                OR (read_scope_until>clock_timestamp() AND read_revoked_at IS NULL))
            ORDER BY id
        """),
            dict(owner=owner, asset=asset_id),
        )
        return [dict(row) for row in rows.mappings()]

    async def mcp_connection_receipt(
        self, owner, asset_id, operation=None, *, claim=None
    ):
        if claim:
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,120))"),
                dict(key=f"{owner}/{operation}"),
            )
        row = await one(
            self.session,
            """
            SELECT connection_id,operation_id,request_digest,revision,action,impact,external,
                   publication_revision,discovery_id,started_at,finished_at,
              CASE WHEN status='checking' AND started_at<statement_timestamp()-interval '2 minutes'
                 THEN 'unknown' ELSE status END AS status
            FROM workbench_mcp_connection_changes WHERE owner_actor_id=:owner
              AND ((CAST(:op AS uuid) IS NOT NULL AND operation_id=:op)
                OR (CAST(:op AS uuid) IS NULL AND connection_id=:asset))
            ORDER BY started_at DESC,operation_id DESC LIMIT 1
        """,
            owner=owner,
            op=operation,
            asset=asset_id,
        )
        if not row and (not operation or claim):
            return None
        if row and claim and row.request_digest != claim:
            raise IdempotencyConflict(
                "This operation already requested a different change"
            )
        if not row or str(row.connection_id) != str(asset_id):
            raise NotFound("Change receipt not found")
        return ConnectionReceipt.model_validate(
            {k: row[k] for k in ConnectionReceipt.model_fields}
        )

    async def record_connection_change(
        self,
        owner,
        preview,
        operation,
        proof,
        status,
        *,
        publication=None,
        external="none",
        discovery=None,
    ):
        await self.session.execute(
            text("""
            INSERT INTO workbench_mcp_connection_changes
              (owner_actor_id,connection_id,operation_id,request_digest,action,revision,impact,
               status,publication_revision,external,discovery_id,finished_at)
            VALUES (:owner,:asset,:operation,:proof,:action,:base,cast(:impact as jsonb),
               :status,:publication,:external,:discovery,CASE WHEN :status='checking' THEN NULL ELSE clock_timestamp() END)
        """),
            dict(
                owner=owner,
                asset=preview.connection_id,
                operation=operation,
                proof=proof,
                action=preview.action,
                base=preview.revision,
                impact=preview.impact.model_dump_json(),
                status=status,
                publication=publication,
                external=external,
                discovery=discovery,
            ),
        )

    async def finish_connection_resume(self, discovery, status, publication):
        await self.session.execute(
            text("""
          UPDATE workbench_mcp_connection_changes SET status=:status,publication_revision=:publication,finished_at=clock_timestamp()
          WHERE discovery_id=:id AND status='checking'
        """),
            dict(id=discovery, status=status, publication=publication),
        )

    async def confirm_connection_revocation(self, owner, operation, revision):
        await self.session.execute(
            text("""
          UPDATE workbench_mcp_connection_changes SET external='revoked',publication_revision=:revision,finished_at=clock_timestamp()
          WHERE owner_actor_id=:owner AND operation_id=:operation AND external='unconfirmed'
        """),
            dict(owner=owner, operation=operation, revision=revision),
        )
