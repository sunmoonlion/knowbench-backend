from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.workbench import collaboration_runtime
from app.domain.workbench.errors import (
    StaleStateVersion,
)
from app.infrastructure.workbench.command_scope import (
    _COMMAND_ROUTE,
    _DEVICE_AVAILABLE,
    _DISPATCH_HOLD,
    _PROJECT_HOLDER,
    _TURN_SUPPORTED,
    _event_thread,
    _route_parameters,
    _same_turn,
)
from app.infrastructure.workbench.owner_visibility import (
    hidden_session,
    hidden_task,
)
from app.infrastructure.workbench.transaction_support import _j


class TurnControl:
    session: AsyncSession
    require_dispatch: Callable[..., Awaitable[None]]

    async def require_clear_dispatch(self, session_id: str) -> None:
        if await self.session.scalar(
            text(f"""
            SELECT EXISTS (SELECT 1 FROM workbench_commands WHERE session_id=:s
            AND kind IN ('turn.start','session.start_thread','turn.interrupt') AND {_DISPATCH_HOLD})
        """),
            {"s": session_id},
        ):
            raise StaleStateVersion(
                "Verify the original command before starting another turn"
            )

    async def reading_draft(self, owner, reference):
        result = await self.session.execute(
            text(
                "SELECT draft,source_digest FROM workbench_reading_drafts "
                "WHERE actor_id=:owner AND reference=:ref AND expires_at>clock_timestamp()"
            ),
            {"owner": owner, "ref": reference},
        )
        row = result.mappings().one_or_none()
        return dict(row) if row else None

    async def save_reading_draft(self, owner, reference, signature, expires, draft):
        await self.session.execute(
            text("""DELETE FROM workbench_reading_drafts WHERE reference IN (
            SELECT reference FROM workbench_reading_drafts WHERE expires_at<=statement_timestamp()
            ORDER BY expires_at LIMIT 100 FOR UPDATE SKIP LOCKED)""")
        )
        result = await self.session.scalar(
            text("""INSERT INTO workbench_reading_drafts
            (actor_id,reference,draft,source_digest,expires_at)
            SELECT :owner,:ref,CAST(:draft AS jsonb),:signature,:expires
            WHERE CAST(:expires AS timestamptz)>clock_timestamp()
            ON CONFLICT DO NOTHING RETURNING reference"""),
            {
                "owner": owner,
                "ref": reference,
                "draft": _j(draft),
                "signature": signature,
                "expires": expires,
            },
        )
        if not result:
            raise StaleStateVersion("Reading changed or expired")

    async def lock_turn_request(self, owner: str, request_id: str) -> None:
        # The first turn has no session to lock. The database key also protects
        # against another worker accepting it under a different session.
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": f"workbench.turn:{owner}:{request_id}"},
        )

    async def accepted_request(self, owner: str, request_id: str) -> dict | None:
        result = await self.session.execute(
            text(f"""
            SELECT r.*, c.status AS command_status, c.agent_target AS command_target,
                   c.payload->'agent_dispatch'->>'definition_version' AS requested_version,
                   CASE WHEN c.dispatch_state='ready' AND (
                     s.agent_target=c.agent_target AND s.sandbox_id=c.sandbox_id AND {_COMMAND_ROUTE}
                   ) IS NOT TRUE THEN 'check' ELSE c.dispatch_state END AS dispatch_state,
                   (c.status='pending' AND c.dispatch_state='ready' AND c.dispatched_at IS NULL
                    AND ({_TURN_SUPPORTED}) IS NOT TRUE) AS version_hold,
                   (c.status IN ('pending','claimed') AND c.dispatch_state='ready'
                    AND c.dispatched_at IS NULL AND NOT {_DEVICE_AVAILABLE}) AS device_hold,
                   blocker.active AS project_hold, blocker.visible_session AS blocking_session,
                   c.capability_scope,
                   st.operation_id,st.requested_turn,st.interrupt_id,si.dispatch_state AS interrupt_state,
                   ack.turn_id, ack.ack_count, ack.thread_id AS accepted_thread,
                   ack.command_id AS accepted_command, s.thread_id AS current_thread,
                   EXISTS(SELECT 1 FROM workbench_session_events e
                       WHERE e.session_id=r.session_id AND e.event_type='turn/completed'
                        AND e.cursor>r.cursor AND ack.ack_count=1
                        AND {_same_turn("e", "ack.thread_id", "ack.turn_id")}) AS finished
            FROM workbench_turn_requests r
            JOIN workbench_sessions s ON s.id=r.session_id AND s.owner_actor_id=r.owner_actor_id
            LEFT JOIN workbench_commands c ON c.id=r.command_id AND c.session_id=r.session_id
            LEFT JOIN LATERAL (
                SELECT true AS active,
                    CASE WHEN a.owner_actor_id=r.owner_actor_id AND NOT {hidden_task("a")}
                        AND EXISTS (SELECT 1 FROM workbench_sessions holder
                             WHERE holder.id=a.session_id AND holder.owner_actor_id=r.owner_actor_id
                               AND holder.project_id=s.project_id AND holder.archived_at IS NULL
                               AND NOT {hidden_session("holder")})
                        THEN a.session_id END AS visible_session
                {_PROJECT_HOLDER}
                  AND c.dispatch_state='ready' AND c.dispatched_at IS NULL
                  AND c.status IN ('pending','claimed')
                ORDER BY a.created_at,a.id LIMIT 1
            ) blocker ON TRUE
            LEFT JOIN workbench_turn_stops st ON st.owner_actor_id=r.owner_actor_id AND st.request_id=r.request_id
            LEFT JOIN workbench_commands si ON si.id=st.interrupt_id
            LEFT JOIN LATERAL (
                SELECT count(*) AS ack_count, min({_event_thread("e")}) AS thread_id,
                    min(e.payload->>'command_id') AS command_id,
                    min(nullif(e.payload#>>'{{turn,id}}','')) FILTER (
                      WHERE e.cursor>r.cursor AND e.payload->>'request_id'=r.request_id
                       AND {_same_turn("e", _event_thread("e"), "e.payload->'turn'->>'id'")} AND
                       (NOT (e.payload ? 'command_id') OR e.payload->>'command_id'=r.command_id::text)
                    ) AS turn_id
                FROM workbench_session_events e
                WHERE e.session_id=r.session_id AND e.event_type='turn/accepted'
                  AND (e.payload->>'request_id'=r.request_id OR e.payload->>'command_id'=r.command_id::text)
                  AND coalesce(e.payload->>'by','user')='user'
            ) ack ON TRUE
            WHERE r.owner_actor_id=:owner AND r.request_id=:request
        """),
            {
                "owner": owner,
                "request": request_id,
                **_route_parameters(),
            },
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def record_turn_stop(
        self, owner: str, request_id: str, operation: str, turn_id: str | None
    ) -> None:
        recorded = await self.session.scalar(
            text("""
            INSERT INTO workbench_turn_stops(owner_actor_id,request_id,operation_id,requested_turn)
            VALUES (:owner,:request,:op,:turn)
            ON CONFLICT DO NOTHING RETURNING operation_id
        """),
            {"owner": owner, "request": request_id, "op": operation, "turn": turn_id},
        )
        if not recorded:
            raise StaleStateVersion("Stop operation was already bound")

    async def bind_interrupt(self, owner: str, request_id: str, command: str) -> None:
        bound = await self.session.scalar(
            text("""
            UPDATE workbench_turn_stops SET interrupt_id=:command
            WHERE owner_actor_id=:owner AND request_id=:request AND interrupt_id IS NULL RETURNING operation_id
        """),
            {"owner": owner, "request": request_id, "command": command},
        )
        if not bound:
            raise StaleStateVersion("Stop already dispatched")

    async def withdraw_prepared_start(self, cmd: dict) -> None:
        # Only the original dispatcher, immediately before calling turn/start.
        await self.require_dispatch(cmd)
        changed = await self.session.scalar(
            text("""
             UPDATE workbench_commands SET status='done',dispatch_state='cancelled',finished_at=clock_timestamp()
             WHERE id=:id AND kind='turn.start' AND dispatch_state='sent' AND EXISTS (
                SELECT 1 FROM workbench_turn_requests r JOIN workbench_turn_stops st USING(owner_actor_id,request_id)
                WHERE r.command_id=:id AND st.interrupt_id IS NULL
             ) RETURNING id
        """),
            {"id": cmd["id"]},
        )
        if not changed:
            raise StaleStateVersion("No matching stop request")

    async def task_interrupt_state(
        self, session_id: str, task_id: str, command: str
    ) -> str:
        # An interrupt acknowledgement only proves the request reached the host.
        # Require the original thread and turn's completion to report an ended turn.
        state = await self.session.scalar(
            text(f"""
            SELECT CASE
              WHEN EXISTS (SELECT FROM workbench_session_events e
                WHERE e.session_id=c.session_id AND e.event_type='turn/completed'
                  AND {_same_turn("e", "c.payload->>'thread_id'", "c.payload->>'turn_id'")})
                THEN 'ended'
              WHEN c.dispatch_state='ready' AND c.status IN ('pending','claimed') THEN 'queued'
              WHEN EXISTS (SELECT FROM workbench_session_events e
                WHERE e.session_id=c.session_id AND e.event_type='turn/stop_requested'
                  AND e.payload->>'command_id'=c.id::text AND e.payload @> c.payload)
                THEN 'requested'
              ELSE 'check' END
            FROM workbench_commands c
            WHERE c.id=:cmd AND c.session_id=:sid AND c.kind='turn.interrupt'
              AND c.payload->>'task_id'=:task
        """),
            {"cmd": command, "sid": session_id, "task": task_id},
        )
        return state or "check"

    async def change_task_control(
        self, task_id: str, *, revision: int, paused: bool
    ) -> None:
        # A pause must not invalidate an outstanding clarification by advancing
        # task.state_version. Its own version is checked at claim and send.
        current = await self.session.scalar(
            text("""
           UPDATE workbench_tasks SET control_revision=control_revision+1,
             paused_at=CASE WHEN :pause THEN clock_timestamp() END
           WHERE id=:tid AND control_revision=:rev RETURNING control_revision
        """),
            {"tid": task_id, "rev": revision, "pause": paused},
        )
        if current is None:
            raise StaleStateVersion("The commission control changed")

    async def cancel_task_commands(
        self, session_id: str, task_id: str
    ) -> list[str | None]:
        # Workers holding a ready command must still pass require_dispatch.
        rows = await self.session.execute(
            text("""
            UPDATE workbench_commands c
            SET status='done',dispatch_state='cancelled',finished_at=clock_timestamp()
            WHERE c.session_id=:sid AND c.status IN ('pending','claimed')
              AND c.dispatch_state='ready' AND c.dispatched_at IS NULL
              AND ((c.kind IN ('task.drive','task.reconnect') AND c.payload->>'task_id'=:task)
                OR (c.kind='approval.respond' AND EXISTS (
                    SELECT 1 FROM workbench_interactions i
                    WHERE i.session_id=c.session_id AND i.task_id::text=:task
                      AND i.id::text=c.payload->>'interaction_id')))
            RETURNING CASE WHEN c.kind='approval.respond' THEN c.payload->>'interaction_id' END
        """),
            {"sid": session_id, "task": task_id},
        )
        return list(rows.scalars())

    async def cancel_before_dispatch(
        self, session_id: str, command: str, request_id: str
    ) -> bool:
        return bool(
            await self.session.scalar(
                text("""
            UPDATE workbench_commands SET status='done',dispatch_state='cancelled',finished_at=clock_timestamp()
            WHERE id=:command AND session_id=:session AND kind='turn.start'
              AND payload->>'request_id'=:request AND status IN ('pending','claimed') AND dispatch_state='ready'
              AND dispatched_at IS NULL RETURNING id
        """),
                {"command": command, "session": session_id, "request": request_id},
            )
        )

    async def record_turn_request(self, record: dict) -> None:
        await self.session.execute(
            text("""
            INSERT INTO workbench_turn_requests
             (owner_actor_id,request_id,request_digest,entry,session_id,session_revision,kind,project_id,cursor,command_id)
            VALUES (:owner,:request_id,:request_digest,:entry,:session_id,:session_revision,:kind,:project_id,:cursor,:command_id)
        """),
            record,
        )

    async def enqueue_command(
        self, *, session_id: str, sandbox_id: str, kind: str, payload: dict
    ) -> str:
        cid = str(uuid.uuid4())
        # Read the target from the trusted session, never from caller-supplied arguments.
        routing = await self.session.execute(
            text("""SELECT s.agent_target, s.owner_actor_id FROM workbench_sessions s
                    JOIN workbench_sandboxes b ON b.id=s.sandbox_id AND b.owner_actor_id=s.owner_actor_id
                    WHERE s.id=:session AND b.id=:sandbox"""),
            {"session": session_id, "sandbox": sandbox_id},
        )
        row = routing.first()
        if row is None or not row[0]:
            raise StaleStateVersion("Command has no matching session and sandbox")
        target, owner = row
        collaboration_runtime.reject_identity(payload)
        if kind in ("task.drive", "task.reconnect", "approval.respond"):
            control = await self.session.execute(
                text("""
                SELECT t.id,t.control_revision FROM workbench_tasks t
                WHERE t.session_id=:s AND t.owner_actor_id=:o AND
                  ((:reply AND EXISTS(SELECT FROM workbench_interactions i WHERE i.task_id=t.id
                    AND i.session_id=t.session_id AND i.id::text=:iid))
                  OR (NOT :reply AND t.id::text=:tid))
                FOR UPDATE OF t
            """),
                {
                    "s": session_id,
                    "o": owner,
                    "reply": kind == "approval.respond",
                    "iid": str(payload.get("interaction_id")),
                    "tid": str(payload.get("task_id")),
                },
            )
            existing = control.first()
            if not existing and (kind != "approval.respond" or "task_id" in payload):
                raise StaleStateVersion(
                    "Command requires its original session and task"
                )
            if existing:
                payload = {
                    **payload,
                    "task_id": str(existing.id),
                    "control_revision": existing.control_revision,
                }
        payload = collaboration_runtime.runtime.prepare_command(target, kind, payload)
        await self.session.execute(
            text(
                """insert into workbench_commands (id, session_id, sandbox_id, kind, payload, agent_target)
                   values (:id, :s, :sb, :k, cast(:p as jsonb), :target)"""
            ),
            {
                "id": cid,
                "s": session_id,
                "sb": sandbox_id,
                "k": kind,
                "p": _j(payload),
                "target": target,
            },
        )
        return cid
