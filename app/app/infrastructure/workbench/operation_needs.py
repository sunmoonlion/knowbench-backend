"""Origin, selection and continuation references share the existing session transaction."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.operation_requests import (
    NeedEntry,
    OriginalQuestion,
    PendingNeed,
)
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.infrastructure.workbench.mcp_intake import one


class OperationNeedRepository:
    session: AsyncSession

    async def need_question(self, owner, sid, request_id=None):
        row = await one(
            self.session,
            """
          SELECT r.request_id,r.cursor,r.session_revision,r.command_id,
                 c.payload->'agent_dispatch' assignment,c.payload->>'text' question,
                 c.payload->>'operation_need' parent, c.payload->'resources' resources,
                 (c.status IN ('pending','claimed') AND c.payload->>'by'='user'
                  AND NOT EXISTS (SELECT 1 FROM workbench_turn_stops st
                       WHERE st.owner_actor_id=r.owner_actor_id AND st.request_id=r.request_id)) preparing,
                 NOT EXISTS (SELECT 1 FROM workbench_turn_requests other WHERE other.session_id=r.session_id
                    AND other.cursor>r.cursor) latest
          FROM workbench_turn_requests r JOIN workbench_commands c ON c.id=r.command_id AND c.session_id=r.session_id
          WHERE r.owner_actor_id=:owner AND r.session_id=:sid AND c.kind='turn.start'
             AND r.request_id=coalesce(:request,r.request_id) ORDER BY r.cursor DESC LIMIT 1
        """,
            owner=owner,
            sid=sid,
            request=request_id,
        )

        return OriginalQuestion.model_validate(row) if row else None

    async def register_need(
        self,
        owner,
        session,
        question,
        scope,
        invocation,
        revision,
        demand,
        targets,
        fingerprint,
    ):
        result = await one(
            self.session,
            """
            INSERT INTO workbench_operation_needs(owner_actor_id,session_id,request_id,session_revision,
              thread_id,turn_id,scope_id,invocation_key,call_id,function_digest,demand_digest,demand,named_ids)
            VALUES (:owner,:sid,:request,:version,:thread,:turn,:scope,:key,:call,:function,:digest,
                CAST(:demand AS jsonb),:named)
            ON CONFLICT(owner_actor_id,request_id,demand_digest) DO NOTHING RETURNING id
        """,
            owner=owner,
            sid=invocation.session_id,
            request=question.request_id,
            version=session["state_version"],
            thread=invocation.thread_id,
            turn=invocation.turn_id,
            scope=scope,
            key=invocation.key,
            call=invocation.call_id,
            function=revision.digest,
            digest=fingerprint,
            demand=demand.model_dump_json(),
            named=targets,
        )
        return result.id if result else None

    async def operation_need(self, owner, sid, need_id, *, lock=False):
        result = await one(
            self.session,
            """
            SELECT * FROM workbench_operation_needs WHERE owner_actor_id=:owner AND session_id=:sid AND id=:id
        """
            + (" FOR UPDATE" if lock else ""),
            owner=owner,
            sid=sid,
            id=need_id,
        )
        if not result:
            raise NotFound("Operation request not found")
        return NeedEntry.model_validate(result)

    async def operation_needs(self, owner, sid):
        result = await self.session.execute(
            text("""
          SELECT * FROM workbench_operation_needs WHERE owner_actor_id=:owner AND session_id=:sid
          ORDER BY raised_at DESC
        """),
            dict(owner=owner, sid=sid),
        )
        return [NeedEntry.model_validate(row) for row in result.mappings()]

    async def decided_need(self, owner, request_id):
        return await one(
            self.session,
            """
            SELECT id,state FROM workbench_operation_needs WHERE owner_actor_id=:owner AND request_id=:request
              AND state NOT IN ('open','declined')
        """,
            owner=owner,
            request=request_id,
        )

    async def choose_need(self, row, body, fingerprint, *, choice=None, revision=None):
        if await one(
            self.session,
            """SELECT id FROM workbench_operation_needs
            WHERE owner_actor_id=:owner AND decision_id=:decision""",
            owner=row.owner_actor_id,
            decision=body.decision_id,
        ):
            raise StaleStateVersion("Decision already belongs to another request")
        updated = await one(
            self.session,
            """
            UPDATE workbench_operation_needs SET state=:status,decision_id=:decision,
              decision_digest=:fingerprint,decided_at=clock_timestamp(),choice=CAST(:choice AS jsonb),
              selected_revision=:revision
            WHERE owner_actor_id=:owner AND id=:id AND state='open' RETURNING *
        """,
            owner=row.owner_actor_id,
            id=row.id,
            status="waiting" if choice else "declined",
            decision=body.decision_id,
            fingerprint=fingerprint,
            choice=choice.model_dump_json() if choice else None,
            revision=revision,
        )
        if not updated:
            raise StaleStateVersion("Check the existing answer")
        return NeedEntry.model_validate(updated)

    async def waiting_needs(self, held):
        # Never lock a request before its session. The dispatcher rechecks under both locks.
        result = await self.session.execute(
            text("""
            SELECT n.id,n.session_id,n.owner_actor_id FROM workbench_operation_needs n
            JOIN workbench_sessions s ON s.id=n.session_id AND s.owner_actor_id=n.owner_actor_id
            WHERE n.state='waiting' AND s.sandbox_id=any(CAST(:held AS uuid[]))
              AND (s.state_version<>n.session_revision OR s.archived_at IS NOT NULL OR
                EXISTS(SELECT FROM workbench_turn_stops st WHERE st.owner_actor_id=n.owner_actor_id AND st.request_id=n.request_id)
                OR EXISTS(SELECT FROM workbench_turn_requests r JOIN workbench_turn_requests later
                   ON later.session_id=r.session_id AND later.cursor>r.cursor
                   WHERE r.owner_actor_id=n.owner_actor_id AND r.request_id=n.request_id)
                OR EXISTS(SELECT FROM workbench_session_events e WHERE e.session_id=n.session_id
                   AND e.event_type='turn/completed' AND coalesce(e.payload#>>'{turn,id}',e.payload->>'turnId')=n.turn_id))
            ORDER BY n.decided_at LIMIT 20
        """),
            dict(held=list(held)),
        )
        return [PendingNeed.model_validate(item) for item in result.mappings()]

    async def continuation_hold(self, row):
        from app.infrastructure.workbench.command_scope import _same_turn

        event = await one(
            self.session,
            f"""
            SELECT count(*) total, bool_and(e.payload#>>'{{turn,status}}'='completed') success
            FROM workbench_session_events e JOIN workbench_turn_requests r ON r.session_id=e.session_id
              AND r.owner_actor_id=:owner AND r.request_id=:request
            WHERE e.session_id=:sid AND e.cursor>r.cursor AND e.event_type='turn/completed'
              AND {_same_turn("e", ":thread", ":turn")}
        """,
            owner=row.owner_actor_id,
            request=row.request_id,
            sid=row.session_id,
            thread=row.thread_id,
            turn=row.turn_id,
        )
        if not event or event.total != 1 or not event.success:
            return "unconfirmed"
        if await self.session.scalar(
            text("""
            SELECT EXISTS(SELECT FROM workbench_calls WHERE owner_actor_id=:owner AND session_id=:sid
              AND detail#>>'{invocation,turn_id}'=:turn AND detail#>>'{invocation,thread_id}'=:thread
              AND status NOT IN ('succeeded','failed','declined','not_dispatched','expired'))
        """),
            dict(
                owner=row.owner_actor_id,
                sid=row.session_id,
                turn=row.turn_id,
                thread=row.thread_id,
            ),
        ):
            return "original_action"
        return None

    async def continuation_calls(self, row, turn):
        # Only calls actually admitted for this exact account and continued turn.
        result = await self.session.scalars(
            text("""
            SELECT id FROM workbench_calls WHERE origin='managed'
               AND owner_actor_id=:owner AND session_id=:sid
               AND detail#>>'{invocation,thread_id}'=:thread
               AND detail#>>'{invocation,turn_id}'=:turn
               AND detail->>'connection_id'=:connection AND detail->>'revision'=:revision
               AND detail#>>'{tool,name}'=:operation
            ORDER BY created_at,id
            """),
            dict(
                owner=row.owner_actor_id,
                sid=row.session_id,
                thread=row.thread_id,
                turn=turn,
                connection=row.choice["connection_id"],
                revision=str(row.choice["revision"]),
                operation=row.choice["operation"],
            ),
        )
        return list(result)

    async def finish_waiting(self, row, *, reason=None, request=None):
        cancelled = reason in ("stopped", "replaced", "control")
        result = await one(
            self.session,
            """
          UPDATE workbench_operation_needs SET state=:state,blocked_reason=:reason,continuation_id=:request,
              cancelled_at=CASE WHEN :cancelled THEN clock_timestamp() END
          WHERE id=:id AND owner_actor_id=:owner AND state='waiting' RETURNING id
        """,
            owner=row.owner_actor_id,
            id=row.id,
            state="cancelled" if cancelled else "blocked" if reason else "queued",
            cancelled=cancelled,
            reason=reason,
            request=request,
        )
        if not result:
            raise StaleStateVersion("Continuation already handled")

    async def block_queued_need(self, command, reason):
        await self.session.execute(
            text("""
          UPDATE workbench_operation_needs n SET blocked_reason=:reason
          FROM workbench_turn_requests r WHERE r.command_id=:command AND n.continuation_id=r.request_id
          AND n.owner_actor_id=r.owner_actor_id AND n.session_id=r.session_id AND n.state='queued'
        """),
            dict(reason=reason, command=command),
        )
