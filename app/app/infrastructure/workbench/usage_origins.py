"""Correlate the owner's receipts to their original session or individual resource operation."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.workbench.owner_visibility import (
    hidden_session,
    visible_session_entry,
)

# Only conversation metering adds the selected connection at capture time.
# Instructions already carry it in the original fact, including an explicit null.
_ORIGINAL_METER = """
    JOIN workbench_meter_facts m ON m.ref=o.ref AND m.owner=o.owner
      AND m.fact=CASE WHEN o.fact->>'kind'='conversation'
                      THEN o.fact-'connection' ELSE o.fact END
"""


class UsageOrigins:
    session: AsyncSession

    async def organization_meter(
        self, owner: str, reference: UUID
    ) -> dict[str, Any] | None:
        # A billing link can identify the original library request, never its private session.
        row = (
            (
                await self.session.execute(
                    text(f"""
            SELECT o.ref,o.occurred,o.fact,o.ack,t.idempotency_key AS operation
            FROM workbench_usage_outbox o
            {_ORIGINAL_METER}
            JOIN workbench_attempts a ON a.id=o.ref
            JOIN workbench_tasks t ON t.id=a.task_id AND t.owner_actor_id=o.owner
            JOIN workbench_sessions s ON s.id=t.session_id AND s.owner_actor_id=o.owner
            WHERE o.ref=:ref AND o.owner=:owner AND o.ack->>'nature'='provider_estimate'
              AND o.fact->>'kind'='instruction' AND a.session_id=s.id
              AND t.pack_source='library-organize' AND t.profile_id=t.pack_source
              AND s.origin=t.pack_source AND t.project_id IS NULL AND s.project_id IS NULL
              AND t.pack_snapshot->>'owner'=o.owner::text
              AND t.idempotency_key=t.pack_snapshot#>>'{{request,operation_id}}'
        """),
                    dict(owner=owner, ref=reference),
                )
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row else None

    async def usage_origins(
        self,
        owner: str,
        *,
        reference: str | None = None,
        session_id: str | None = None,
        event: str | None = None,
    ) -> list[dict]:
        """Read one original receipt, or the visible meters of one session or event."""
        if (reference is None) == (session_id is None) or (event and not session_id):
            raise ValueError("Specify one receipt or session")
        # The immutable outbox must still match the event, task and attempt.
        # Duplicate turn acknowledgements never pick a winner.
        where = "o.ref=:ref" if reference else "s.id=:session"
        if event:
            where += " AND origin.id=:event"
        rows = await self.session.execute(
            text(f"""
            SELECT o.ref,o.occurred,o.fact,o.ack,s.archived_at IS NOT NULL AS archived,
                origin.id AS opening
            FROM workbench_usage_outbox o
            {_ORIGINAL_METER}
            JOIN workbench_sessions s ON s.id::text=o.fact->>'session'
                AND s.owner_actor_id=o.owner
            LEFT JOIN workbench_session_events u ON u.id=o.ref AND u.session_id=s.id
                AND u.event_type='thread/tokenUsage/updated'
            LEFT JOIN LATERAL (SELECT (array_agg(e.id))[1] AS id FROM workbench_session_events e WHERE e.session_id=s.id
                AND {visible_session_entry("e")} AND (
                    (o.fact->>'attempt' IS NOT NULL AND e.event_type='attempt/opened'
                        AND e.attempt_id::text=o.fact->>'attempt'
                        AND e.task_id::text=o.fact->>'task')
                    OR (o.fact->>'attempt' IS NULL AND o.fact->>'task' IS NULL
                        AND e.event_type='turn/accepted' AND e.kind='turn'
                        AND e.payload->>'by'='user'
                        AND e.payload->>'thread_id'=nullif(u.payload->>'threadId','')
                        AND e.payload#>>'{{turn,id}}'=nullif(u.payload->>'turnId','')
                        AND EXISTS (
                            SELECT 1 FROM workbench_turn_requests r
                            WHERE r.session_id=e.session_id AND r.owner_actor_id=o.owner
                            AND r.request_id=e.payload->>'request_id'
                            AND r.command_id::text=e.payload->>'command_id'
                            AND r.cursor<u.cursor
                        ))
                )
                HAVING count(*)=1) origin ON true
            WHERE {where} AND o.owner=:owner
                AND o.fact->>'source'='knowbench' AND NOT {hidden_session("s")}
                AND (o.fact->>'kind'<>'conversation'
                    OR (u.id IS NOT NULL AND {visible_session_entry("u")}))
            ORDER BY o.occurred,o.ref
            """),
            dict(owner=owner, ref=reference, event=event, session=session_id),
        )
        return [dict(r) for r in rows.mappings()]

    async def usage_history(
        self, session_id: str, thread_id: str, turn_id: str | None
    ) -> list[dict[str, Any]]:
        """Locked by the writer. Return the last thread total and this turn's receipts."""
        rows = await self.session.execute(
            text("""
                WITH reports AS NOT MATERIALIZED (
                    SELECT cursor, payload->>'turnId' AS turn_id,
                           coalesce(payload->'tokenUsage',payload->'usage') AS report,
                           payload#>'{cost,call_tokens}' AS call_tokens,
                           payload#>'{cost,price}' AS price
                    FROM workbench_session_events
                    WHERE session_id=:session AND event_type='thread/tokenUsage/updated'
                      AND coalesce(payload->>'threadId',payload#>>'{thread,id}',
                                   payload#>>'{turn,threadId}',payload#>>'{item,threadId}')=:thread
                )
                SELECT turn_id,report,call_tokens,price FROM reports
                WHERE turn_id IS NOT DISTINCT FROM CAST(:turn AS text)
                   OR cursor=(SELECT max(cursor) FROM reports
                              WHERE jsonb_typeof(report->'total')='object')
                ORDER BY cursor DESC
            """),
            {"session": session_id, "thread": thread_id, "turn": turn_id},
        )
        return [dict(row) for row in rows.mappings()]

    async def resource_meters(self, owner, row):
        """Use only the eligible history row, including the author's own program trial."""
        turn = row["turn_id"]
        invocation = row["d"].get("invocation")
        thread = invocation.get("thread_id") if isinstance(invocation, dict) else None
        if not isinstance(thread, str):
            thread = None
        instruction = row["execution"] == "formal_instruction"
        # A model turn can contain several operations and several usage events.
        # The task's internal ledger IDs are never Billing references.
        if (
            not turn
            or (row["task_id"] and turn not in (row["turn_ids"] or ()))
            or (
                row["attempt_thread"]
                and thread != row["attempt_thread"]
                and not instruction
            )
        ):
            turn = None
        script = row["record_id"] if row["script_debit"] else None
        if not script and not (turn and (instruction or thread)):
            return []
        result = await self.session.execute(
            text(f"""
            WITH candidates(ref,kind) AS (
                SELECT CAST(:script AS uuid),'script'
                UNION ALL SELECT CAST(:instruction AS uuid),'instruction'
                UNION ALL SELECT e.id,'conversation' FROM workbench_session_events e
                WHERE e.session_id=:session AND e.event_type='thread/tokenUsage/updated' AND e.payload ? 'cost'
                  AND e.payload->>'threadId'=:thread AND e.payload->>'turnId'=:turn
                  AND {visible_session_entry("e")}
            )
            SELECT meter.*
            FROM candidates c
            LEFT JOIN (
                SELECT o.ref,o.occurred,o.fact,o.ack,o.issue
                FROM workbench_usage_outbox o
                {_ORIGINAL_METER}
                WHERE o.owner=:owner AND o.fact->>'source'='knowbench'
                  AND o.fact->>'session'=CAST(:session AS text)
                  AND o.fact->>'task' IS NOT DISTINCT FROM :task
                  AND o.fact->>'attempt' IS NOT DISTINCT FROM :attempt
            ) meter ON meter.ref=c.ref AND meter.fact->>'kind'=c.kind
            WHERE c.ref IS NOT NULL
            ORDER BY meter.occurred,meter.ref
            """),
            dict(
                owner=owner,
                script=script,
                instruction=row["attempt_id"] if instruction and turn else None,
                session=row["session_id"],
                task=str(row["task_id"]) if row["task_id"] else None,
                attempt=str(row["attempt_id"]) if row["attempt_id"] else None,
                thread=thread if not instruction else None,
                turn=turn,
            ),
        )
        return [dict(item) for item in result.mappings()]
