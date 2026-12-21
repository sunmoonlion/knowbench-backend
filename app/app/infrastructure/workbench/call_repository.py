"""Shared persistent call identities. Business authorization stays in application code."""

import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import NotFound
from app.infrastructure.workbench.capability_repository import DECISION_VIEW, row

# The command boundary and worker use the same deadline predicates. Only a
# script's dedicated collector can decide whether its Job was ever started.
_DUE = """c.kind='tool' AND (
  (c.status='dispatching' AND c.updated_at < statement_timestamp()-interval '2 minutes'
    AND NOT EXISTS (SELECT 1 FROM workbench_link_actions l WHERE l.call_id=c.id
        AND to_timestamp((l.request->'task'->>'expires')::bigint)>statement_timestamp())
    AND (c.origin <> 'managed' OR coalesce(c.detail->>'execution_kind','') NOT IN ('skill_script','formal_script','registry_script'))
    AND (c.detail->>'execution_kind' IS DISTINCT FROM 'formal_instruction' OR EXISTS
      (SELECT 1 FROM workbench_tasks t WHERE t.id=c.task_id AND t.active_attempt_id IS DISTINCT FROM c.attempt_id))) OR
  (c.status='awaiting_approval' AND EXISTS
    (SELECT 1 FROM workbench_interactions i WHERE i.id=c.interaction_id
      AND (i.expires_at <= statement_timestamp() OR i.status IN ('cancelled','expired'))))
)"""


class CallRepositoryMixin:
    session: AsyncSession
    transaction: Callable[[], AbstractAsyncContextManager[Any]]

    async def pending_mcp_item(self, session_id, thread, turn, server, tool, arguments):
        # Codex 0.170 sends the tool and parameters, but no item ID, on a permission request.
        # Never guess between concurrent identical actions or use an already answered one.
        result = await self.session.execute(
            text("""
            WITH events AS (
                SELECT event_type, payload->'item' AS item
                FROM workbench_session_events
                WHERE session_id=:sid AND payload->>'threadId'=:thread
                  AND (payload->>'turnId'=:turn OR payload#>>'{turn,id}'=:turn)
                  AND event_type IN ('item/started','item/completed','turn/completed')
            )
            SELECT e.item FROM events e
            WHERE e.event_type='item/started' AND e.item->>'type'='mcpToolCall'
              AND e.item->>'server'=:server AND e.item->>'tool'=:tool
              AND e.item->'arguments'=CAST(:args AS jsonb)
              AND NOT EXISTS (SELECT FROM events done WHERE done.event_type='turn/completed'
                 OR (done.event_type='item/completed' AND done.item->>'id'=e.item->>'id'))
              AND NOT EXISTS (SELECT FROM workbench_approval_log l
                 WHERE l.session_id=:sid AND l.summary->>'threadId'=:thread
                   AND l.summary->>'turnId'=:turn AND l.summary->>'itemId'=e.item->>'id'
                   AND l.dispatch_at IS NOT NULL)
            LIMIT 2"""),
            dict(
                sid=session_id,
                thread=thread,
                turn=turn,
                server=server,
                tool=tool,
                args=json.dumps(arguments, allow_nan=False),
            ),
        )
        items = result.scalars().all()
        return items[0] if len(items) == 1 else None

    async def attempt_operation(
        self, owner: str, task_id: str, attempt_id: str
    ) -> dict | None:
        """Read a managed operation from the original attempt. A logical method can
        now project a later retry, so never use its current attempt as the source.
        """
        records = await self.session.execute(
            text("""
                SELECT c.*, p.kind AS parent_kind, p.origin AS parent_origin,
                       p.parent_call_id AS ancestor_id, p.call_key AS parent_key
                FROM workbench_attempts a
                JOIN workbench_tasks t ON t.id=a.task_id AND t.session_id=a.session_id
                JOIN workbench_calls c ON c.attempt_id=a.id AND c.session_id=t.session_id
                    AND c.task_id=t.id AND c.owner_actor_id=t.owner_actor_id
                LEFT JOIN workbench_calls p ON p.id=c.parent_call_id AND p.task_id=t.id
                    AND p.session_id=t.session_id AND p.owner_actor_id=t.owner_actor_id
                WHERE t.owner_actor_id=:owner AND t.id=:task AND a.id=:attempt
                  AND c.kind='tool' AND c.origin='managed'
                LIMIT 2
            """),
            {"owner": owner, "task": task_id, "attempt": attempt_id},
        )
        items = records.mappings().all()
        return row(items[0]) if len(items) == 1 else None

    async def list_task_calls(self, owner, task_id):
        """Complete task call ledger for reconciliation, not a paginated UI view."""
        result = await self.session.execute(
            text("""SELECT * FROM workbench_calls
                WHERE owner_actor_id=:o AND task_id=:t ORDER BY created_at,id"""),
            {"o": owner, "t": task_id},
        )
        return [row(item) for item in result.mappings()]

    async def call_by_key(self, owner, session_id, key):
        result = (
            (
                await self.session.execute(
                    text(f"""SELECT c.*, {DECISION_VIEW} FROM workbench_calls c
          WHERE c.owner_actor_id=:o AND c.session_id=:s AND c.call_key=:k"""),
                    {"o": owner, "s": session_id, "k": key},
                )
            )
            .mappings()
            .first()
        )
        return row(result) if result else None

    async def add_call(self, call):
        columns = (
            "id",
            "owner_actor_id",
            "session_id",
            "kind",
            "origin",
            "call_key",
            "parent_call_id",
            "task_id",
            "attempt_id",
            "registration_id",
            "registration_digest",
            "source_asset_id",
            "connection_id",
            "interaction_id",
            "digest",
            "status",
        )
        values = {key: call.get(key) for key in columns}
        values["detail"] = json.dumps(call["detail"])
        result = (
            (
                await self.session.execute(
                    text(
                        f"INSERT INTO workbench_calls({','.join(columns)},detail) VALUES "
                        f"({','.join(':' + key for key in columns)},cast(:detail as jsonb)) "
                        "ON CONFLICT(owner_actor_id,session_id,call_key) DO NOTHING RETURNING *"
                    ),
                    values,
                )
            )
            .mappings()
            .first()
        )
        if result:
            return row(result)
        existing = await self.call_by_key(
            call["owner_actor_id"], call["session_id"], call["call_key"]
        )

        assert existing is not None
        return existing

    async def finish_platform_call(self, owner, call, result, status):
        # Only the adapter holding the original invocation can settle a lost reply.
        await self.session.execute(
            text("""UPDATE workbench_calls SET status=:status,
            detail=jsonb_set(detail,'{response}',cast(:response as jsonb)),updated_at=statement_timestamp()
            WHERE owner_actor_id=:owner AND session_id=:sid AND id=:cid AND call_key=:key
            AND kind='tool' AND origin='platform' AND digest=:digest AND status IN ('dispatching','unknown')
            AND NOT jsonb_exists(detail,'response') AND detail=cast(:intent as jsonb)"""),
            {
                "status": status,
                "response": json.dumps(result),
                "owner": owner,
                "sid": call["session_id"],
                "cid": call["id"],
                "key": call["call_key"],
                "digest": call["digest"],
                "intent": json.dumps(call["detail"]),
            },
        )

    async def update_call_status(self, owner, parent_id, child_id, status):
        await self.session.execute(
            text("""UPDATE workbench_calls p SET status=:status,updated_at=statement_timestamp()
             FROM workbench_calls c
             WHERE p.owner_actor_id=:owner AND p.id=:parent AND p.kind='method' AND p.origin='method'
             AND p.call_key LIKE 'formal-session:%' AND p.task_id IS NULL AND p.parent_call_id IS NULL
             AND c.id=:child AND c.parent_call_id=p.id AND c.owner_actor_id=:owner AND c.session_id=p.session_id
             AND c.interaction_id=p.interaction_id AND p.detail->>'child_call_id'=c.id::text"""),
            {"parent": parent_id, "child": child_id, "owner": owner, "status": status},
        )

    async def update_call(self, owner, call_id, status, detail):
        result = await self.session.execute(
            text("""UPDATE workbench_calls SET
          status=:status,detail=cast(:d as jsonb),updated_at=now(),receipt_retry_at=NULL,receipt_problem=NULL
          WHERE owner_actor_id=:o AND id=:id RETURNING id"""),
            {"o": owner, "id": call_id, "status": status, "d": json.dumps(detail)},
        )
        if result.scalar_one_or_none() is None:
            raise NotFound("call not found")

    async def grant_call_read_scope(self, owner, call_id, key, expires):
        await self.session.execute(
            text("""UPDATE workbench_calls
            SET read_scope_key=:key,read_scope_until=:expires
            WHERE owner_actor_id=:o AND id=:id AND status='awaiting_approval'"""),
            {"o": owner, "id": call_id, "key": key, "expires": expires},
        )

    async def active_call_read_scope(
        self, owner, session_id, key, resources, *, origin=None
    ):
        result = await self.session.execute(
            text("""SELECT id FROM workbench_calls
            WHERE owner_actor_id=:o AND session_id=:s AND read_scope_key=:key
            AND detail->'operation'->'resources' @> cast(:resources as jsonb)
            AND status='succeeded' AND read_scope_until>clock_timestamp() AND read_revoked_at IS NULL
            AND (cast(:origin AS uuid) IS NULL OR id=cast(:origin AS uuid))
            ORDER BY created_at DESC,id LIMIT 1"""),
            {
                "o": owner,
                "s": session_id,
                "key": key,
                "origin": origin,
                "resources": json.dumps(resources),
            },
        )
        value = result.scalar_one_or_none()
        return str(value) if value else None

    async def read_approval_impact(self, owner, grant):
        # The decision is independent of this informational count. Failed statistics
        # must not roll back or prevent the owner from stopping this exact grant.
        from sqlalchemy.exc import SQLAlchemyError

        try:
            async with self.session.begin_nested():
                result = await self.session.execute(
                    text("""
                    WITH scope AS (
                        SELECT id, status,read_scope_key,read_revoked_at,read_scope_until,
                            detail->'operation'->'resources' AS resources,
                            (id=:grant OR coalesce(detail->>'read_approval_id','')=cast(:grant AS uuid)::text) AS linked
                        FROM workbench_calls WHERE owner_actor_id=:o AND session_id=:s AND origin='managed'
                    )
                    SELECT count(*) filter(where linked AND status='succeeded') AS succeeded,
                        count(*) filter(where linked AND status='pending_dispatch') AS pending,
                        count(*) filter(where linked AND status='dispatching') AS in_flight,
                        count(*) filter(where linked AND status='unknown') AS unknown,
                        count(*) filter(where linked AND status IN ('not_dispatched','failed')) AS failed,
                        count(*) filter(where not linked AND status='succeeded' AND read_scope_key=:key
                            AND read_revoked_at IS NULL AND read_scope_until>statement_timestamp()
                            AND resources @> cast(:resources as jsonb)) AS independent
                    FROM scope"""),
                    {
                        "o": owner,
                        "s": grant["session_id"],
                        "grant": grant["id"],
                        "key": grant["read_scope_key"],
                        "resources": json.dumps(
                            grant["detail"]["operation"]["resources"]
                        ),
                    },
                )
                return dict(result.mappings().one())
        except SQLAlchemyError:
            return None

    async def withdraw_read_approval(self, owner, grant, operation_id):
        from sqlalchemy.exc import IntegrityError

        from app.domain.workbench.errors import IdempotencyConflict

        try:
            return bool(
                await self.session.scalar(
                    text("""UPDATE workbench_calls
                SET read_revoked_at=clock_timestamp(),read_withdrawal_id=:op
                WHERE owner_actor_id=:o AND session_id=:s AND id=:grant AND interaction_id=:iid
                AND origin='managed' AND read_scope_key=:key AND read_scope_until=:deadline
                AND read_revoked_at IS NULL AND read_scope_until>clock_timestamp() RETURNING id"""),
                    {
                        "o": owner,
                        "s": grant["session_id"],
                        "grant": grant["id"],
                        "op": operation_id,
                        "iid": grant["interaction_id"],
                        "key": grant["read_scope_key"],
                        "deadline": grant["read_scope_until"],
                    },
                )
            )
        except IntegrityError as exc:
            raise IdempotencyConflict("Withdrawal number already used") from exc

    async def update_method_call_state(self, task_id, state):
        # Projection of the authoritative Task; no independent method state machine.
        await self.session.execute(
            text("""UPDATE workbench_calls SET status=:state,
          updated_at=now() WHERE kind='method' AND parent_call_id IS NULL AND task_id=:id"""),
            {"id": task_id, "state": state.lower()},
        )
        active = await self.session.scalar(
            text("SELECT active_attempt_id FROM workbench_tasks WHERE id=:id"),
            {"id": task_id},
        )
        if active is not None:
            await self.project_method_attempt(str(active))

    async def project_method_attempt(self, attempt_id):
        # A late receipt from a replaced dispatch cannot overwrite the current
        # projection. All transitions still originate from Task/Attempt.
        await self.session.execute(
            text("""UPDATE workbench_calls c SET
                status=CASE WHEN t.state='WAITING' AND a.status IN ('CREATED','RUNNING')
                            THEN 'waiting' ELSE lower(a.status) END,
                attempt_id=a.id,updated_at=now()
                FROM workbench_attempts a, workbench_tasks t
                WHERE a.id=:id AND t.id=a.task_id AND t.active_attempt_id=a.id
                  AND c.id::text=a.refs->>'method_call_id'
                  AND c.task_id=t.id AND c.kind='method'
                  AND c.parent_call_id IS NOT NULL"""),
            {"id": attempt_id},
        )

    async def pending_dispatches(self):
        # Discovery does not claim work. The winner must lock the original
        # task, session and call and revalidate all of the original authority.
        result = await self.session.execute(
            text("""
           SELECT owner_actor_id,id,status,updated_at,receipt_retry_at FROM workbench_calls
            WHERE status='pending_dispatch' AND kind='tool' AND origin='managed'
            AND (NOT detail ? 'program_turn' OR attempt_id IS NOT NULL)
            AND NOT EXISTS (SELECT FROM workbench_tasks t WHERE t.id=workbench_calls.task_id AND t.paused_at IS NOT NULL)
            AND updated_at < statement_timestamp()-interval '5 seconds'
            AND (receipt_retry_at IS NULL OR receipt_retry_at <= statement_timestamp())
            ORDER BY updated_at,id LIMIT 16
        """)
        )
        return [dict(item) for item in result.mappings()]

    async def due_call_scopes(self):
        """Discover without claiming. Recheck after taking the task and session locks."""
        result = await self.session.execute(
            text(f"""
            SELECT c.owner_actor_id,c.session_id,c.task_id
            FROM workbench_calls c
            WHERE ({_DUE}) OR (
                c.kind='tool' AND c.status='expired' AND c.origin='managed'
                AND c.detail->'method'->>'attempt_id'=c.attempt_id::text
                AND EXISTS (SELECT 1 FROM workbench_tasks t
                    JOIN workbench_interactions i ON i.id=t.active_interaction_id
                    WHERE t.id=c.task_id AND t.owner_actor_id=c.owner_actor_id
                    AND t.session_id=c.session_id AND t.state='WAITING' AND t.active_attempt_id=c.attempt_id
                    AND i.id=c.interaction_id AND i.status='expired' AND t.cancel_requested_at IS NULL
                    AND i.attempt_id=c.attempt_id AND i.subject_digest=c.digest
                    AND i.target_state_version=t.state_version AND c.detail->'method'->>'task_id'=c.task_id::text
                    AND i.task_id=t.id AND i.session_id=t.session_id AND i.kind='tool_approval'
                    AND i.prompt->'subject'->>'capability_call_id'=c.id::text)
            )
            GROUP BY c.owner_actor_id,c.session_id,c.task_id
            ORDER BY min(c.updated_at),c.session_id,c.task_id LIMIT 64
        """)
        )
        return [dict(row) for row in result.mappings()]

    async def recover_calls(self, owner, session_id):
        async with self.transaction():
            await self.session.execute(
                text(f"""WITH settled AS (
                    UPDATE workbench_calls c SET
                        status=CASE WHEN c.status='dispatching' THEN 'unknown' ELSE 'expired' END,
                        updated_at=statement_timestamp()
                    WHERE c.owner_actor_id=:o AND c.session_id=:s AND {_DUE}
                    RETURNING id, status, parent_call_id, interaction_id
                )
                UPDATE workbench_calls root SET status=c.status,updated_at=statement_timestamp()
                FROM settled c WHERE root.id=c.parent_call_id AND root.session_id=:s
                  AND root.owner_actor_id=:o AND root.kind='method' AND root.origin='method'
                  AND root.task_id IS NULL AND root.parent_call_id IS NULL
                  AND root.call_key LIKE 'formal-session:%' AND root.interaction_id=c.interaction_id
                  AND root.detail->>'child_call_id'=c.id::text"""),
                {"o": owner, "s": session_id},
            )
            # Expiry is neither a user's refusal nor permission to drop sibling waits.
            await self.session.execute(
                text("""update workbench_interactions i set status='expired',consumed_at=now()
                    from workbench_calls c where c.owner_actor_id=:o and c.session_id=:s
                      and c.status='expired' and c.kind='tool' and c.origin='managed'
                      and c.interaction_id=i.id and c.session_id=i.session_id
                      and i.kind='tool_approval' and i.status='pending' and i.expires_at<=statement_timestamp()
                      and i.prompt->'subject'->>'capability_call_id'=c.id::text"""),
                {"o": owner, "s": session_id},
            )
