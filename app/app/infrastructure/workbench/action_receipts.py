"""Runtime action records, delivery attempts and original provider checks."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import NotFound
from app.infrastructure.workbench.action_projection import (
    ACTION_EVIDENCE,
    DECISION_VIEW,
    INSTRUCTION_CLEANUP,
    row,
)

# Only a reserve without a final debit, or a settled Job awaiting deletion, is due.
PENDING_SCRIPTS = """
    FROM workbench_calls c
    JOIN workbench_budget_ledger h ON h.script_call_id=c.id AND h.entry='reserve'
    LEFT JOIN workbench_budget_ledger d ON d.script_call_id=c.id AND d.entry='consume'
    WHERE c.detail->>'execution_kind' IN ('formal_script','registry_script')
      AND c.status <> 'pending_dispatch'
      AND (c.detail ? 'script_cleanup_pending' OR d.script_call_id IS NULL)
"""


class ActionReceipts:
    session: AsyncSession
    transaction: Callable[[], AbstractAsyncContextManager[Any]]
    get_session: Callable[..., Awaitable[dict[str, Any]]]

    async def instruction_read_scope(self, owner, session_id, read_id):
        return await self.session.scalar(
            text("""
                SELECT e.payload->>'scope_id'
                FROM workbench_session_events e
                JOIN workbench_sessions s ON s.id=e.session_id
                WHERE s.owner_actor_id=:owner AND e.session_id=:session_id
                  AND e.id=:read_id AND e.event_type='capability/skill_read'
            """),
            dict(owner=owner, session_id=session_id, read_id=read_id),
        )

    async def instruction_read(
        self, owner, session_id, scope, turn, skill, revision, digest
    ):
        # Only nonempty slices actually returned by the verified reader count.
        # Anchor to the first slice at offset zero, even after a later reread.
        return (
            await self.session.execute(
                text("""
            WITH parts AS (
                SELECT e.id,e.cursor,(payload->>'offset')::int AS start_at,
                       (payload->>'text_end')::int AS end_at,
                       payload->>'eof'='true' AS finished
                FROM workbench_session_events e
                JOIN workbench_sessions s ON s.id=e.session_id
                WHERE s.owner_actor_id=:owner AND e.session_id=:session_id
                  AND e.event_type='capability/skill_read'
                  AND e.payload->>'path'='SKILL.md' AND e.payload ? 'text_end'
                  AND e.payload->>'skill_id'=:skill AND e.payload->>'digest'=:digest
                  AND e.payload->>'revision'=:revision AND e.payload->>'scope_id'=:scope
                  AND e.payload#>>'{invocation,turn_id}'=:turn
            )
            SELECT (array_agg(id ORDER BY cursor) FILTER (WHERE start_at=0))[1]::text
            FROM parts HAVING range_agg(int4range(start_at,end_at)) @>
                int4range(0,max(end_at) FILTER (WHERE finished))
        """),
                dict(
                    owner=owner,
                    session_id=session_id,
                    scope=scope,
                    turn=turn,
                    skill=skill,
                    revision=str(revision),
                    digest=digest,
                ),
            )
        ).scalar_one_or_none()

    async def lock_program_task(self, owner, call):
        # Lock just the owner-bound metering task without exposing an internal
        # task through the browser's generic task controls.
        row = await self.session.execute(
            text("""
            SELECT t.id FROM workbench_tasks t
            WHERE t.owner_actor_id=:owner AND t.id=:task AND t.session_id=:sid
              AND t.pack_source='turn-program' AND t.idempotency_key=:cid
              AND t.pack_digest=:basis FOR UPDATE
        """),
            dict(
                owner=owner,
                task=call["task_id"],
                sid=call["session_id"],
                cid=str(call["id"]),
                basis=call["digest"],
            ),
        )
        if row.first() is None:
            from app.domain.workbench.errors import NotFound

            raise NotFound("Check the original program action")

    async def reject_unstarted_program(self, owner, task):
        await self.session.execute(
            text("""
            UPDATE workbench_calls SET status='not_dispatched',updated_at=now()
            WHERE owner_actor_id=:owner AND session_id=:sid AND id::text=:cid
              AND detail#>>'{program_turn,call_id}'=id::text AND digest=:basis
              AND status='pending_dispatch' AND task_id IS NULL
        """),
            dict(
                owner=owner,
                sid=task["session_id"],
                cid=task["idempotency_key"],
                basis=task["pack_digest"],
            ),
        )

    async def bind_program_attempt(self, owner, task, attempt_id, call_id):
        row = await self.session.execute(
            text("""
            UPDATE workbench_calls c SET task_id=:task,attempt_id=:attempt,updated_at=now()
            WHERE c.id=:cid AND c.owner_actor_id=:owner AND c.session_id=:sid
              AND c.detail->>'execution_kind'='registry_script' AND c.status='pending_dispatch'
              AND c.detail#>>'{program_turn,call_id}'=c.id::text AND c.digest=:basis
              AND c.task_id IS NULL AND c.attempt_id IS NULL
            RETURNING c.id
        """),
            dict(
                owner=owner,
                task=task["id"],
                attempt=attempt_id,
                cid=call_id,
                sid=task["session_id"],
                basis=task["pack_digest"],
            ),
        )
        if row.first() is None:
            from app.domain.workbench.errors import IdempotencyConflict

            raise IdempotencyConflict("Program approval already assigned")

    async def external_accounts(self, owner, status, at, after, limit):
        records = await self.session.execute(
            text("""
            SELECT a.id,a.name,a.status,a.revision,a.detail->>'url' AS service,
              a.detail->>'account_label' AS account,a.detail#>'{oauth,scopes}' AS scopes,
              greatest(a.updated_at,history.activity) AS activity,history.calls,
              (SELECT count(*) FROM workbench_capability_selections b
               WHERE b.owner_actor_id=a.owner_actor_id AND jsonb_exists(b.detail->'bindings',a.id::text)) AS bindings
            FROM workbench_capability_assets a
            CROSS JOIN LATERAL (
              SELECT count(DISTINCT c.id) AS calls, greatest(max(c.updated_at),max(h.created_at)) AS activity
              FROM workbench_calls c
              LEFT JOIN workbench_external_checks h ON h.call_id=c.id
              WHERE c.connection_id=a.id AND c.origin='managed' AND c.owner_actor_id=a.owner_actor_id
                AND c.detail#>>'{tool,name}'='a2a_submit_task'
            ) history
            WHERE a.owner_actor_id=:o AND a.kind='connection' AND a.detail#>>'{oauth,protocol}'='a2a'
              AND (cast(:status AS text) IS NULL OR a.status=:status)
              AND (cast(:at AS timestamptz) IS NULL OR
                  (greatest(a.updated_at,history.activity),a.id)<(:at,cast(:after AS uuid)))
            ORDER BY activity DESC,a.id DESC LIMIT :limit
        """),
            {"o": owner, "status": status, "at": at, "after": after, "limit": limit},
        )
        return [dict(r) for r in records.mappings()]

    async def external_submissions(self, owner, connection, at, after, limit):
        records = await self.session.execute(
            text("""
           SELECT c.* FROM workbench_calls c
           JOIN workbench_sessions s ON s.id=c.session_id AND s.owner_actor_id=c.owner_actor_id
           WHERE c.owner_actor_id=:o AND c.connection_id=:a AND c.origin='managed'
             AND c.detail#>>'{tool,name}'='a2a_submit_task'
             AND (cast(:at AS timestamptz) IS NULL OR (c.created_at,c.id)<(:at,cast(:after AS uuid)))
           ORDER BY c.created_at DESC,c.id DESC LIMIT :limit
        """),
            {"o": owner, "a": connection, "at": at, "after": after, "limit": limit},
        )
        return [row(r) for r in records.mappings()]

    async def external_evidence(self, call):
        # A pre-upgrade reconciliation counts only on the original account and work.
        result = await self.session.execute(
            text("""
          SELECT recent.id,recent.status,recent.action,recent.created_at,known.remote_id,known.remote_state,
              EXISTS(SELECT 1 FROM workbench_external_checks h WHERE h.call_id=c.id AND h.action='cancel') AS canceled,
              ARRAY(SELECT DISTINCT r.detail#>>'{result,structuredContent,id}'
                FROM workbench_calls r
                WHERE r.owner_actor_id=c.owner_actor_id AND r.connection_id=c.connection_id AND r.session_id=c.session_id
                  AND r.origin='managed' AND r.status='succeeded'
                  AND r.detail->>'revision'=c.detail->>'revision'
                  AND r.detail#>>'{tool,name}'='a2a_reconcile_task'
                  AND r.detail#>>'{arguments,call_id}'=c.id::text
                  AND r.detail#>>'{result,structuredContent,submission_call_id}'=c.id::text LIMIT 2) AS reconciled
          FROM workbench_calls c
          LEFT JOIN LATERAL (SELECT * FROM workbench_external_checks h WHERE h.call_id=c.id
               ORDER BY created_at DESC,id DESC LIMIT 1) recent ON TRUE
          LEFT JOIN LATERAL (SELECT * FROM workbench_external_checks h WHERE h.call_id=c.id
               AND status='confirmed' ORDER BY created_at DESC,id DESC LIMIT 1) known ON TRUE
          WHERE c.id=:id AND c.owner_actor_id=:o
        """),
            {"id": call["id"], "o": call["owner_actor_id"]},
        )
        return dict(result.mappings().one())

    async def legacy_cancellation(self, call, remote_id):
        return await self.session.scalar(
            text("""
            SELECT EXISTS(SELECT 1 FROM workbench_calls r WHERE r.owner_actor_id=:owner
              AND r.connection_id=:connection AND r.origin='managed'
              AND r.detail#>>'{tool,name}'='a2a_cancel_task' AND r.detail#>>'{arguments,id}'=:remote
              AND r.status IN ('dispatching','unknown','succeeded'))
        """),
            {
                "owner": call["owner_actor_id"],
                "connection": call["connection_id"],
                "remote": remote_id,
            },
        )

    async def claim_external_check(self, check_id, call_id, body):
        result = await self.session.scalar(
            text("""
          INSERT INTO workbench_external_checks (id,call_id,action,snapshot,status)
          VALUES (:id,:call,:action,:snapshot,'checking') ON CONFLICT DO NOTHING RETURNING id
        """),
            {
                "id": check_id,
                "call": call_id,
                "action": body.action,
                "snapshot": body.snapshot,
            },
        )
        return bool(result)

    async def finish_external_check(self, check_id, receipt):
        await self.session.execute(
            text("""
            UPDATE workbench_external_checks SET status=:status,remote_id=:remote,remote_state=:state
            WHERE id=:id AND status='checking'
        """),
            {
                "id": check_id,
                "remote": receipt[0] if receipt else None,
                "state": receipt[1] if receipt else None,
                "status": "confirmed" if receipt else "unknown",
            },
        )

    async def record_browser_step(self, owner, call_id, generation, step, event, proof):
        saved = await self.session.scalar(
            text("""
            INSERT INTO workbench_browser_steps(call_id,generation,step,event,proof)
            SELECT c.id,:generation,:step,:event,:proof FROM workbench_calls c
            WHERE c.id=:id AND c.owner_actor_id=:owner AND c.status='dispatching'
                AND c.detail#>>'{operation,browser,location}'='cloud_browser'
            ON CONFLICT DO NOTHING RETURNING ordinal
        """),
            dict(
                owner=owner,
                id=call_id,
                generation=generation,
                step=step,
                event=event,
                proof=proof,
            ),
        )
        return saved is not None

    async def turn_operation_records(self, owner, session_id, thread, turn, generation):
        """Counts include pending decisions. Only the actual receipt proves the result."""
        rows = await self.session.execute(
            text("""SELECT c.connection_id, c.detail#>>'{tool,name}' AS name,
                    c.detail->>'revision' AS revision, count(*) AS records,
                    (array_agg(c.id ORDER BY c.created_at DESC,c.id DESC))[1] AS latest
                FROM workbench_calls c
                WHERE c.origin='managed' AND c.kind='tool' AND c.owner_actor_id=:owner
                  AND c.session_id=:sid AND c.connection_id IS NOT NULL
                  AND c.detail->>'runtime'=:generation
                  AND c.detail#>>'{invocation,thread_id}'=:thread
                  AND c.detail#>>'{invocation,turn_id}'=:turn
                  AND c.detail#>>'{invocation,server}'='sunmoon_capabilities'
                GROUP BY 1,2,3"""),
            {
                "owner": owner,
                "sid": session_id,
                "thread": thread,
                "turn": turn,
                "generation": generation,
            },
        )
        return [dict(r) for r in rows.mappings()]

    async def capability_calls(self, owner, session_id, call_id=None):
        await self.get_session(session_id, owner_actor_id=owner)
        return [
            row(r)
            for r in (
                await self.session.execute(
                    text(
                        f"""SELECT c.*, {DECISION_VIEW}, grant_call.read_revoked_at AS origin_read_revoked_at,
                        {ACTION_EVIDENCE}
                        FROM workbench_calls c LEFT JOIN workbench_calls grant_call
                        ON grant_call.id=cast(c.detail->>'read_approval_id' AS uuid)
                        AND grant_call.owner_actor_id=c.owner_actor_id AND grant_call.session_id=c.session_id
                        WHERE c.origin='managed' AND c.owner_actor_id=:o AND c.session_id=:s
                        AND (cast(:call_id AS uuid) IS NULL OR c.id=cast(:call_id AS uuid))
                        ORDER BY c.created_at DESC LIMIT 100"""
                    ),
                    {"o": owner, "s": session_id, "call_id": call_id},
                )
            ).mappings()
        ]

    async def capability_call_by_invocation(self, owner, session_id, invocation_key):
        result = (
            (
                await self.session.execute(
                    text("""SELECT * FROM workbench_calls
            WHERE owner_actor_id=:o AND session_id=:s AND call_key=:k AND origin='managed'"""),
                    {"o": owner, "s": session_id, "k": invocation_key},
                )
            )
            .mappings()
            .first()
        )
        return row(result) if result else None

    async def cleanup_backlog(self):
        # Retries update call/Attempt metadata. Only immutable lifecycle times
        # measure how long a reservation or a retired unit has actually waited.
        counts = await self.session.execute(
            text(f"""
            SELECT 'metered_scripts' AS queue, count(*) AS pending,
                floor(greatest(0, extract(epoch FROM statement_timestamp()
                    - min(h.created_at))))::bigint AS oldest_seconds
                {PENDING_SCRIPTS}
            UNION ALL
            SELECT 'instruction_units', count(*),
                floor(greatest(0, extract(epoch FROM statement_timestamp()
                    - min(a.ended_at))))::bigint
            FROM workbench_attempts a WHERE {INSTRUCTION_CLEANUP}
        """)
        )
        return {
            queue: {"pending": pending, "oldest_seconds": age}
            for queue, pending, age in counts
        }

    async def pending_metered_scripts(self):
        result = await self.session.execute(
            text(
                "SELECT c.* "
                + PENDING_SCRIPTS
                + """
                AND (c.receipt_retry_at IS NULL OR c.receipt_retry_at <= now())
                ORDER BY c.receipt_retry_at NULLS FIRST, c.updated_at,c.id LIMIT 100"""
            )
        )
        return [row(r) for r in result.mappings()]

    async def capability_pending_scripts(self):
        result = await self.session.execute(
            text("""SELECT * FROM workbench_calls
            WHERE status='dispatching' AND detail->>'execution_kind'='skill_script'
            AND (receipt_retry_at IS NULL OR receipt_retry_at <= now())
            ORDER BY receipt_retry_at NULLS FIRST,updated_at,id LIMIT 20""")
        )
        return [row(r) for r in result.mappings()]

    async def record_call_poll(self, call, problem=None, delay=0):
        # A concurrent settlement wins. Polling must never move the dispatch deadline.
        async with self.transaction():
            await self.session.execute(
                text("""
                UPDATE workbench_calls SET receipt_problem=:problem,
                    receipt_retry_at=clock_timestamp() + make_interval(secs => :delay)
                WHERE id=:id AND status=:state AND updated_at=:observed
                AND receipt_retry_at IS NOT DISTINCT FROM CAST(:prior AS timestamptz)
            """),
                {
                    "id": call["id"],
                    "state": call["status"],
                    "observed": call["updated_at"],
                    "prior": call.get("receipt_retry_at"),
                    "problem": problem,
                    "delay": delay,
                },
            )

    async def capability_call(self, owner, call_id, *, lock=False):
        r = (
            (
                await self.session.execute(
                    text(
                        f"SELECT c.*, {DECISION_VIEW}, {ACTION_EVIDENCE} FROM workbench_calls c WHERE c.origin='managed' AND c.owner_actor_id=:o AND c.id=:id"
                        + (" FOR UPDATE OF c" if lock else "")
                    ),
                    {"o": owner, "id": call_id},
                )
            )
            .mappings()
            .first()
        )
        if not r:
            raise NotFound("call not found")
        return row(r)
