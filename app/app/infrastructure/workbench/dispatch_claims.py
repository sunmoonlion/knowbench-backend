from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.workbench import COMMAND_BATCH
from app.application.workbench import collaboration_runtime
from app.domain.workbench.engine_observation import EngineUse
from app.domain.workbench.errors import (
    StaleStateVersion,
)
from app.infrastructure.workbench.command_scope import (
    _DISPATCHABLE,
    _EXECUTABLE,
    _LOOKUP_BOUND,
    _LOOKUP_DUE,
    _LOOKUP_SOURCE,
    _SESSION_ROUTE,
    _lookup_parameters,
    _possibly_same_thread,
    _route_parameters,
    _same_turn,
)
from app.infrastructure.workbench.owner_visibility import (
    session_view,
)
from app.infrastructure.workbench.transaction_support import _j


class DispatchClaims:
    session: AsyncSession
    append_event: Callable[..., Awaitable[dict[str, Any]]]

    async def claim_commands(
        self, *, claimed_by: str, limit: int = COMMAND_BATCH
    ) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                f"""update workbench_commands set status = 'claimed', claimed_by = :by, claimed_at = clock_timestamp(),
                       lease_generation=live.generation
                   FROM workbench_sandbox_leases live
                   WHERE live.sandbox_id=workbench_commands.sandbox_id AND live.runner_id=:by
                   AND live.expires_at>clock_timestamp() AND workbench_commands.id in (
                     select c.id from workbench_commands c
                     join workbench_sandbox_leases l on l.sandbox_id = c.sandbox_id
                     join workbench_sessions s on s.id=c.session_id and s.sandbox_id=c.sandbox_id
                          and s.agent_target=c.agent_target
                     where c.status = 'pending' and c.dispatch_state='ready' and l.runner_id = :by and l.expires_at > clock_timestamp()
                       and c.agent_target=any(:targets) and {_DISPATCHABLE}
                     order by c.created_at limit :l for update of c skip locked
                   ) returning workbench_commands.*"""
            ),
            {
                "by": claimed_by,
                "l": limit,
                **_route_parameters(),
                "targets": list(collaboration_runtime.runtime.targets),
            },
        )
        out = []
        for m in r.mappings().all():
            d = dict(m)
            for k in ("id", "session_id", "sandbox_id"):
                d[k] = str(d[k])
            out.append(d)
        return out

    async def _lock_claimed_command(self, command_id: str) -> None:
        # An UPDATE can evaluate the lease predicate before waiting for its
        # target row. Get that lock first so the next statement sees the
        # current lease, including any takeover committed during the wait.
        await self.session.execute(
            text("""SELECT id FROM workbench_commands
                WHERE id=:id AND status='claimed' FOR NO KEY UPDATE"""),
            {"id": command_id},
        )

    async def require_dispatch(
        self, cmd: dict, *, begin: bool = False, scope: str | None = None
    ) -> None:
        # Lock only over a short local transaction. The network call happens after commit.
        await self._lock_claimed_command(cmd["id"])
        row = await self.session.scalar(
            text(f"""
                UPDATE workbench_commands c
                SET dispatch_state='sent', dispatched_at=coalesce(c.dispatched_at,clock_timestamp()),
                    capability_scope=coalesce(:scope,c.capability_scope)
                FROM workbench_sandbox_leases l,workbench_sessions s
                WHERE c.id=:id AND c.status='claimed' AND c.dispatch_state=:phase
                AND c.session_id=:session_id AND c.kind=:kind AND c.payload=CAST(:body AS jsonb)
                AND c.agent_target=:agent_target AND c.sandbox_id=:sandbox_id
                AND c.claimed_by=:claimed_by AND c.claimed_at=:claimed_at
                AND c.lease_generation=:lease_generation AND c.lease_generation=l.generation
                AND l.runner_id=c.claimed_by AND l.sandbox_id=c.sandbox_id AND l.expires_at>clock_timestamp()
                AND s.id=c.session_id AND s.agent_target=c.agent_target AND s.sandbox_id=c.sandbox_id
                AND {_DISPATCHABLE}
                RETURNING c.id
            """),
            {
                **cmd,
                "body": _j(cmd["payload"]),
                **_route_parameters(),
                "scope": scope,
                "phase": "ready" if begin else "sent",
            },
        )
        if row is None:
            raise StaleStateVersion("Command claim expired or target changed")

    async def bind_turn_engine(
        self, cmd: dict, thread_id: str, engine: EngineUse
    ) -> None:
        ordinal = await self.session.scalar(
            text("""
            UPDATE workbench_turn_claims SET engine_use=cast(:evidence as jsonb)
            WHERE command_id=:id AND session_id=:session_id AND generation=:lease_generation
              AND claimed_at=:claimed_at AND dispatch_started_at IS NOT NULL
              AND closed_at IS NULL AND engine_use IS NULL
            RETURNING ordinal
        """),
            {**cmd, "evidence": _j({**engine.record(), "thread": thread_id})},
        )
        if not ordinal:
            raise StaleStateVersion("Original turn claim changed before submission")

    async def verify_start_receipt(self, cmd: dict, thread_id: str) -> None:
        # A late acknowledgement cannot start anything. Keep all original identity
        # and lease fences without requiring the computer to stay connected.
        await self._lock_claimed_command(cmd["id"])
        verified = await self.session.scalar(
            text(f"""
            SELECT 1 FROM workbench_commands c
              JOIN workbench_sandbox_leases l ON l.sandbox_id=c.sandbox_id AND l.generation=c.lease_generation
              JOIN workbench_sessions s ON s.id=c.session_id AND s.sandbox_id=c.sandbox_id AND s.agent_target=c.agent_target
              JOIN workbench_turn_claims h ON h.command_id=c.id AND h.session_id=c.session_id
                AND h.generation=c.lease_generation AND h.claimed_at=c.claimed_at AND h.closed_at IS NULL
                AND h.owner_actor_id=s.owner_actor_id AND h.request_id=c.payload->>'request_id'
                AND h.sandbox_id=c.sandbox_id AND h.agent_target=c.agent_target
                AND h.dispatch_started_at=c.dispatched_at AND h.engine_use->>'thread'=s.thread_id
            WHERE c.id=:id AND c.status='claimed' AND c.kind='turn.start' AND c.dispatch_state='sent'
                AND c.session_id=:session_id AND c.sandbox_id=:sandbox_id AND s.thread_id=:thread
                AND c.payload=cast(:body as jsonb) AND c.agent_target=:agent_target
                AND c.claimed_at=:claimed_at AND c.lease_generation=:lease_generation AND c.claimed_by=:claimed_by
                AND l.runner_id=c.claimed_by AND l.expires_at>clock_timestamp() AND {_EXECUTABLE}
        """),
            {
                **cmd,
                **_route_parameters(),
                "thread": thread_id,
                "body": _j(cmd["payload"]),
            },
        )
        if not verified:
            raise StaleStateVersion("Original turn is no longer bound to this claim")

    async def bind_native_turn(self, cmd: dict, binding: dict) -> None:
        # require_dispatch already checked and locked this exact claim.
        bound = await self.session.scalar(
            text("""
            UPDATE workbench_turn_claims SET native_binding=CAST(:binding AS jsonb)
            WHERE command_id=:id AND session_id=:session_id AND generation=:lease_generation
                AND claimed_at=:claimed_at AND dispatch_started_at IS NOT NULL
                AND closed_at IS NULL AND native_binding IS NULL
            RETURNING ordinal
        """),
            {**cmd, "binding": _j(binding)},
        )
        if not bound:
            raise StaleStateVersion("Original turn claim changed")

    async def take_turn_lookup(self, runner_id: str) -> dict | None:
        row = (
            (
                await self.session.execute(
                    text(f"""
            WITH due AS (
                SELECT h.command_id,h.ordinal,l.generation AS reader_generation
                {_LOOKUP_SOURCE}
                JOIN workbench_sandbox_leases l ON l.sandbox_id=h.sandbox_id
                WHERE {_LOOKUP_DUE} AND l.runner_id=:reader AND l.expires_at>clock_timestamp()
                ORDER BY h.closed_at,h.command_id LIMIT 1 FOR UPDATE OF h SKIP LOCKED
            )
            UPDATE workbench_turn_claims h
            SET lookup_attempts=h.lookup_attempts+1, lookup_generation=d.reader_generation,
                lookup_after=clock_timestamp()+CASE WHEN h.lookup_attempts=0 THEN interval '15 seconds'
                                                      ELSE interval '60 seconds' END
            FROM due d, workbench_commands c
            WHERE h.command_id=d.command_id AND h.ordinal=d.ordinal AND c.id=h.command_id
            RETURNING h.command_id,h.ordinal,h.session_id,h.sandbox_id,h.owner_actor_id,
                      h.request_id,h.native_binding,h.lookup_attempts,h.lookup_generation,c.payload
        """),
                    {**_lookup_parameters(), "reader": runner_id},
                )
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None

    async def verify_turn_lookup(
        self, ticket: dict, runner_id: str, turn_id: str
    ) -> int | None:
        # Caller holds Session, then sandbox. Reject a stale reader even if the
        # new process reuses its runner name or the old reply finally arrived.
        return await self.session.scalar(
            text(f"""
            SELECT r.cursor
            {_LOOKUP_SOURCE}
            JOIN workbench_sandbox_leases l ON l.sandbox_id=h.sandbox_id
            WHERE h.command_id=:command_id AND h.ordinal=:ordinal
                AND h.lookup_generation=:lookup_generation AND h.lookup_attempts=:lookup_attempts
                AND h.lookup_generation=l.generation AND h.lookup_after>clock_timestamp()
                AND h.native_binding=CAST(:binding AS jsonb) AND c.payload=CAST(:payload AS jsonb)
                AND l.runner_id=:reader AND l.expires_at>clock_timestamp()
                AND {_LOOKUP_BOUND}
                AND NOT EXISTS (SELECT 1 FROM workbench_session_events e WHERE e.session_id=h.session_id
                    AND e.event_type='turn/accepted' AND ((e.payload#>>'{{turn,id}}'=:turn_id
                        AND {_possibly_same_thread("e", "s.thread_id")})
                        OR e.payload->>'request_id'=h.request_id OR e.payload->>'command_id'=c.id::text))
                AND NOT EXISTS (SELECT 1 FROM workbench_attempts a WHERE a.session_id=h.session_id
                    AND (a.thread_id IS NULL OR a.thread_id=s.thread_id)
                    AND (a.refs->>'runtime_turn_id'=:turn_id OR a.turn_ids ? :turn_id))
            FOR UPDATE OF c,h,l
        """),
            {
                **_lookup_parameters(),
                **ticket,
                "reader": runner_id,
                "turn_id": turn_id,
                "payload": _j(ticket["payload"]),
                "binding": _j(ticket["native_binding"]),
            },
        )

    async def finish_turn_lookup(self, ticket: dict, runner_id: str) -> None:
        found = await self.session.scalar(
            text("""
            WITH matched AS (
              UPDATE workbench_turn_claims h SET recovered_at=clock_timestamp()
              FROM workbench_sandbox_leases l
              WHERE h.command_id=:command_id AND h.ordinal=:ordinal
               AND l.sandbox_id=h.sandbox_id AND l.generation=h.lookup_generation
               AND l.runner_id=:reader AND l.expires_at>clock_timestamp()
               AND h.lookup_generation=:lookup_generation AND h.lookup_attempts=:lookup_attempts
               AND h.lookup_after>clock_timestamp() AND h.recovered_at IS NULL AND h.outcome='check'
              RETURNING h.command_id
            )
            UPDATE workbench_commands c SET status='done',dispatch_state='confirmed',error=NULL
            FROM matched WHERE c.id=matched.command_id AND c.status='failed' AND c.dispatch_state='check'
            RETURNING c.id
        """),
            {**ticket, "reader": runner_id},
        )
        if not found:
            raise StaleStateVersion("Turn lookup no longer held")

    async def defer_unsent_claim(self, cmd: dict) -> None:
        # This worker observed a local refusal before marking dispatch. Never
        # free a sent operation, a different claim or a newer lease generation.
        await self.session.execute(
            text("""
            UPDATE workbench_commands c SET status='pending', claimed_at=NULL,
                claimed_by=NULL,lease_generation=NULL
            FROM workbench_sandbox_leases l
            WHERE c.id=:id AND c.kind=:kind AND c.kind IN ('turn.start','session.start_thread')
              AND c.session_id=:session_id AND c.sandbox_id=:sandbox_id AND c.agent_target=:agent_target
              AND c.payload=CAST(:body AS jsonb) AND c.status='claimed'
              AND c.dispatch_state='ready' AND c.dispatched_at IS NULL
              AND c.claimed_by=:claimed_by AND c.claimed_at=:claimed_at
              AND c.lease_generation=:lease_generation AND l.sandbox_id=c.sandbox_id
              AND l.runner_id=c.claimed_by AND l.generation=c.lease_generation
              AND l.expires_at>clock_timestamp()
        """),
            {**cmd, "body": _j(cmd["payload"])},
        )

    async def finish_command(
        self,
        command_id: str,
        *,
        claimed_by: str,
        claimed_at: datetime,
        lease_generation: str,
        error: str | None = None,
        start_withheld: bool = False,
    ) -> bool:
        await self._lock_claimed_command(command_id)
        row = await self.session.scalar(
            text("""UPDATE workbench_commands c
                SET status=:st,finished_at=clock_timestamp(),error=:e,dispatch_state=:phase
                FROM workbench_sandbox_leases l, workbench_sessions s
                WHERE c.id=:id AND c.status='claimed' AND c.dispatch_state='sent'
                AND c.claimed_by=:by AND c.claimed_at=:at AND c.lease_generation=:generation
                AND c.sandbox_id=l.sandbox_id AND c.lease_generation=l.generation
                AND l.runner_id=c.claimed_by AND l.expires_at>clock_timestamp()
                AND s.id=c.session_id AND s.agent_target=c.agent_target AND s.sandbox_id=c.sandbox_id
                AND (NOT :withheld OR (c.kind='turn.start' AND NOT EXISTS (
                   SELECT FROM workbench_session_events e
                    WHERE e.session_id=c.session_id AND e.event_type='turn/accepted'
                      AND (e.payload->>'command_id'=c.id::text OR e.payload->>'request_id'=c.payload->>'request_id')
                ) AND NOT EXISTS (
                   SELECT FROM workbench_turn_claims h WHERE h.command_id=c.id AND h.native_binding IS NOT NULL
                )))
                RETURNING c.id"""),
            {
                "st": "failed" if error else "done",
                "phase": "cancelled"
                if start_withheld
                else "check"
                if error
                else "confirmed",
                "withheld": start_withheld,
                "e": error,
                "id": command_id,
                "by": claimed_by,
                "at": claimed_at,
                "generation": lease_generation,
            },
        )
        return row is not None

    async def requeue_stale_commands(self) -> int:
        # Host ACKs survive a crash before finish_command. Never synthesize a receipt.
        rows = await self.session.execute(
            text("""
            WITH lost AS (
                SELECT c.id,c.dispatch_state,
                    c.kind='turn.start' AND 1=(
                        SELECT count(*) FROM workbench_session_events e
                        WHERE e.session_id=c.session_id AND e.event_type='turn/accepted'
                        AND e.payload->>'command_id'=c.id::text
                        AND e.payload->>'request_id'=c.payload->>'request_id'
                        AND nullif(e.payload#>>'{turn,id}','') IS NOT NULL
                    ) AS acknowledged
                FROM workbench_commands c
                WHERE c.status='claimed' AND c.dispatch_state IN ('ready','sent')
                AND c.agent_target=ANY(:targets) AND NOT EXISTS (
                    SELECT 1 FROM workbench_sandbox_leases l WHERE l.sandbox_id=c.sandbox_id
                    AND l.generation=c.lease_generation AND l.runner_id=c.claimed_by
                    AND l.expires_at>clock_timestamp()
                ) FOR UPDATE OF c SKIP LOCKED
            )
            UPDATE workbench_commands c
            SET status=CASE WHEN x.acknowledged THEN 'done' WHEN x.dispatch_state='ready' THEN 'pending' ELSE 'failed' END,
                dispatch_state=CASE WHEN x.acknowledged THEN 'confirmed' WHEN x.dispatch_state='ready' THEN 'ready' ELSE 'check' END,
                finished_at=CASE WHEN x.acknowledged OR x.dispatch_state='sent' THEN clock_timestamp() END,
                error=CASE WHEN NOT x.acknowledged AND x.dispatch_state='sent' THEN 'dispatch_verification_required' END,
                claimed_by=CASE WHEN x.acknowledged OR x.dispatch_state='sent' THEN c.claimed_by END,
                claimed_at=CASE WHEN x.acknowledged OR x.dispatch_state='sent' THEN c.claimed_at END,
                lease_generation=CASE WHEN x.acknowledged OR x.dispatch_state='sent' THEN c.lease_generation END
            FROM lost x WHERE c.id=x.id RETURNING c.status,c.session_id,c.id,c.kind,c.payload->>'request_id'
        """),
            {"targets": list(collaboration_runtime.runtime.targets)},
        )
        count = 0
        for state, sid, cid, kind, request in rows:
            if state == "pending":
                count += 1
            elif state == "failed":
                await self.append_event(
                    session_id=str(sid),
                    kind="error",
                    event_type="command/verification_required",
                    payload={
                        "command_id": str(cid),
                        "kind": kind,
                        "request_id": request,
                    },
                )
        return count

    async def get_session_by_thread(
        self, thread_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                f"""SELECT s.* FROM workbench_sessions s
                     WHERE s.thread_id=:t AND s.agent_target=ANY(:targets)
                       AND {_SESSION_ROUTE}"""
                # Match get_session: do not block a concurrent event's FK check
                # while waiting for its cursor advisory lock.
                + (" FOR NO KEY UPDATE OF s" if for_update else "")
            ),
            {"t": thread_id, "targets": list(collaboration_runtime.runtime.targets)},
        )
        row = r.mappings().one_or_none()
        return session_view(row) if row else None

    async def attempt_for_runtime_turn(
        self, *, session_id: str, thread_id: str, turn_id: str
    ) -> dict[str, Any] | None:
        result = await self.session.execute(
            text("""select a.* from workbench_attempts a
                    join workbench_tasks t on t.id = a.task_id
                    join workbench_sessions s on s.id=t.session_id
                    where t.session_id = :session and s.thread_id=:thread
                      and a.thread_id=:thread
                      and (t.thread_id is null or t.thread_id=:thread)
                      and a.refs->>'runtime_turn_id' = :turn"""),
            {"session": session_id, "thread": thread_id, "turn": turn_id},
        )
        rows = result.mappings().all()
        # Ambiguous identity is not authority, even if a corrupted row matches.
        return dict(rows[0]) if len(rows) == 1 else None

    async def is_accepted_user_turn(
        self, *, session_id: str, thread_id: str, turn_id: str
    ) -> bool:
        result = await self.session.execute(
            text(f"""select exists(select 1 from workbench_session_events e
                    join workbench_sessions s on s.id=e.session_id
                    where e.session_id=:session and s.thread_id=:thread
                      and e.event_type='turn/accepted' and e.payload->>'by'='user'
                      and {_same_turn("e", "s.thread_id", ":turn")})"""),
            {"session": session_id, "thread": thread_id, "turn": turn_id},
        )
        return bool(result.scalar())

    async def observed_mcp_call(
        self, *, session_id: str, thread_id: str, turn_id: str, call_id: str
    ) -> dict[str, Any] | None:
        result = await self.session.execute(
            # A completion without a thread cannot prove the call is still live.
            text(f"""select e.payload from workbench_session_events e
                    join workbench_sessions s on s.id=e.session_id
                    where e.session_id=:session and s.thread_id=:thread
                      and e.event_type = 'item/started'
                      and {_same_turn("e", "s.thread_id", ":turn")}
                      and e.payload->'item'->>'id' = :call
                      and e.payload->'item'->>'type' = 'mcpToolCall'
                      and not exists(select 1 from workbench_session_events done
                        where done.session_id = e.session_id
                          and done.event_type = 'turn/completed'
                          and :turn in (done.payload->>'turnId', done.payload->'turn'->>'id')
                          and {_possibly_same_thread("done", "s.thread_id")})
                    order by e.cursor desc limit 1"""),
            {
                "session": session_id,
                "thread": thread_id,
                "turn": turn_id,
                "call": call_id,
            },
        )
        row = result.scalar()
        return dict(row) if row else None
