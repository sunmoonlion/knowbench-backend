from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.outbox import OutboxEvent
from app.domain.workbench.errors import (
    NotFound,
)
from app.infrastructure.repositories.outbox import SqlOutboxRepository
from app.infrastructure.workbench.command_scope import (
    _possibly_same_thread,
    _same_turn,
)
from app.infrastructure.workbench.owner_visibility import (
    hidden_session,
    hidden_task,
    owner_wait,
    retired_session,
    visible_browser_event,
    visible_delegation,
)
from app.infrastructure.workbench.transaction_support import _j
from app.infrastructure.workbench.usage_outbox import capture


def _event(row: Any) -> dict[str, Any]:
    d = dict(row)
    for k in ("id", "session_id", "task_id", "attempt_id"):
        if d.get(k) is not None:
            d[k] = str(d[k])
    return d


class SessionEvents:
    session: AsyncSession
    browser_view: bool

    async def append_event(
        self,
        *,
        session_id: str,
        kind: str,
        event_type: str,
        payload: dict,
        task_id: str | None = None,
        attempt_id: str | None = None,
        meter_connection_id: str | None = None,
    ) -> dict[str, Any]:
        await self.session.execute(
            text("select pg_advisory_xact_lock(hashtextextended(:s, 1))"),
            {"s": session_id},
        )
        r = await self.session.execute(
            text(
                "select coalesce(max(cursor), 0) + 1 from workbench_session_events where session_id = :s"
            ),
            {"s": session_id},
        )
        cursor = int(r.scalar_one())
        eid = str(uuid.uuid4())
        await self.session.execute(
            text("""insert into workbench_session_events (id, session_id, cursor, kind, event_type, payload, task_id, attempt_id)
                    values (:id, :s, :c, :k, :t, cast(:p as jsonb), :task, :attempt)"""),
            {
                "id": eid,
                "s": session_id,
                "c": cursor,
                "k": kind,
                "t": event_type,
                "p": _j(payload),
                "task": task_id,
                "attempt": attempt_id,
            },
        )
        if event_type == "thread/tokenUsage/updated" and "cost" in payload:
            await capture(self.session, eid, meter_connection_id)
        event = {
            "id": eid,
            "session_id": session_id,
            "cursor": cursor,
            "kind": kind,
            "type": event_type,
            "payload": payload,
            "task_id": task_id,
            "attempt_id": attempt_id,
        }
        await SqlOutboxRepository().enqueue(
            self.session,
            OutboxEvent(
                topic="workbench.session_event",
                aggregate_key=session_id,
                deduplication_key=f"evt:{eid}",
                payload=event,
            ),
        )
        return event

    async def append_event_once(
        self,
        *,
        session_id: str,
        kind: str,
        event_type: str,
        payload: dict,
        same: dict[str, Any],
        task_id: str | None = None,
        attempt_id: str | None = None,
    ) -> dict[str, Any] | None:
        """这段对话里还没有同样的事件才记。「同样」= 种类相同，而且内容里含有 same 的各项。

        先拿这段对话的锁再查：两处同时来记，后到的看得见先到的。已经有了就返回 None。
        """
        await self.session.execute(
            text("select pg_advisory_xact_lock(hashtextextended(:s, 1))"),
            {"s": session_id},
        )
        r = await self.session.execute(
            text("""select 1 from workbench_session_events
                    where session_id = :s and event_type = :t
                      and payload @> cast(:same as jsonb) limit 1"""),
            {"s": session_id, "t": event_type, "same": _j(same)},
        )
        if r.first() is not None:
            return None
        return await self.append_event(
            session_id=session_id,
            kind=kind,
            event_type=event_type,
            payload=payload,
            task_id=task_id,
            attempt_id=attempt_id,
        )

    async def browser_event_scope(self, session_id: str, *, owner_actor_id: str) -> str:
        # Include exclusions, not the event cursor. New messages and normal
        # approvals should not force a replay. No private identifier leaves here.
        row = (
            await self.session.execute(
                text(f"""select s.id, s.owner_actor_id, s.project_id,
                   array(select wt.id from workbench_tasks wt
                         where wt.session_id=s.id and {hidden_task("wt")} order by wt.id),
                   array(select e.id from workbench_session_events e
                         where e.session_id=s.id and e.event_type='expert/delegation'
                           and not {visible_delegation("e")} order by e.id),
                   array(select wi.id from workbench_interactions wi
                         where wi.session_id=s.id and ({owner_wait("wi", True)}) is not true
                         order by wi.id),
                   array(select wi.id from workbench_interactions wi
                         where wi.session_id=s.id and wi.audience='owner'
                           and wi.status='pending' and wi.expires_at <= now()
                         order by wi.id)
                from workbench_sessions s where s.id=:session and s.owner_actor_id=:owner
                  and not {hidden_session("s")}
                  and (s.project_id is null or exists (
                      select 1 from workbench_projects p
                      where p.id=s.project_id and p.owner_actor_id=s.owner_actor_id))"""),
                {"owner": owner_actor_id, "session": session_id},
            )
        ).first()
        if row is None:
            raise NotFound("conversation unavailable")
        return hashlib.sha256(json.dumps(list(row), default=str).encode()).hexdigest()

    async def list_events(
        self,
        *,
        session_id: str,
        after_cursor: int = 0,
        limit: int = 500,
        latest_user_prompt: bool = False,
    ) -> list[dict[str, Any]]:
        prompt_filter = (
            "AND e.event_type = 'turn/requested' AND NOT (e.payload ? 'operation_need') AND coalesce(e.payload->>'by', 'user') = 'user'"
            if latest_user_prompt
            else ""
        )
        order = "desc" if latest_user_prompt else "asc"
        # History remains readable after a decision or expiry. A previous
        # opening must not reissue a reply token, even before expiry is recorded.
        payload = "e.payload"
        if self.browser_view:
            payload = """case when e.event_type='interaction/opened' and not exists (
                        select 1 from workbench_interactions wi
                        where wi.session_id=e.session_id and wi.id::text=e.payload->>'interaction_id'
                          and wi.status='pending' and (wi.expires_at is null or wi.expires_at>now())
                    ) then e.payload - 'token' else e.payload end"""
        r = await self.session.execute(
            text(f"""select id, session_id, cursor, kind, event_type as type,
                    {payload} as payload, task_id, attempt_id, created_at
                    from workbench_session_events e where session_id = :s and cursor > :c {prompt_filter}
                    {("and " + visible_browser_event()) if self.browser_view else ""} order by cursor {order} limit :l"""),
            {
                "s": session_id,
                "c": after_cursor,
                "l": 1 if latest_user_prompt else limit,
            },
        )
        events = [_event(m) for m in r.mappings().all()]
        if self.browser_view and events and not latest_user_prompt:
            # Physical cursor gaps can be private events. Match the page and SSE
            # filters, including the visible predecessor across a page boundary.
            previous = 0
            if after_cursor:
                previous = (
                    await self.session.scalar(
                        text(f"""
                    select e.cursor from workbench_session_events e
                    where e.session_id=:s and e.cursor<=:c and {visible_browser_event()}
                    order by e.cursor desc limit 1
                """),
                        {"s": session_id, "c": after_cursor},
                    )
                    or 0
                )
            for event in events:
                event["previous_visible_cursor"] = previous
                previous = event["cursor"]
        return events

    async def latest_activity_events(
        self, *, session_id: str, after_cursor: int
    ) -> list[dict[str, Any]]:
        """Last activity signal and last timestamp since the current attempt started."""
        visible = "and " + visible_browser_event() if self.browser_view else ""
        result = await self.session.execute(
            text(f"""with recent as not materialized (
                select id, cursor, kind, event_type as type, payload, created_at
                from workbench_session_events e
                where session_id = :s and cursor > :c {visible}
            ), selected as (
                (select * from recent order by cursor desc limit 1)
                union all
                (select * from recent where type in ('turn/started','turn/completed','item/completed')
                   or (type = 'item/started' and payload->'item'->>'type' in
                       ('mcpToolCall','commandExecution','agentMessage','reasoning'))
                 order by cursor desc limit 1)
            ) select distinct on (cursor) * from selected order by cursor"""),
            {"s": session_id, "c": after_cursor},
        )
        return [dict(row) for row in result.mappings()]

    async def conversation_digests(
        self, *, project_id: str, owner_actor_id: str
    ) -> list[dict[str, Any]]:
        """一个项目里的各段对话：几轮、第一句话。给专家挑着读。"""
        r = await self.session.execute(
            text(f"""select s.id, s.kind, s.title, s.created_at, s.last_active_at,
                           (select count(*) from workbench_session_events e
                             where e.session_id = s.id
                               and {visible_browser_event()} and e.event_type = 'turn/completed') as turns,
                           (select e.payload->>'text' from workbench_session_events e
                             where e.session_id = s.id
                               and {visible_browser_event()} and e.event_type = 'turn/requested'
                               and coalesce(e.payload->>'by', 'user') = 'user' and not (e.payload ? 'operation_need')
                             order by e.cursor limit 1) as first_message
                    from workbench_sessions s
                    where s.project_id = :p and s.owner_actor_id = :o and not {retired_session("s")}
                    order by s.created_at, s.id"""),
            {"p": project_id, "o": owner_actor_id},
        )
        return [dict(m) for m in r.mappings().all()]

    async def permission_report_payloads(
        self, *, session_id: str, report_id: str
    ) -> list[dict[str, Any]]:
        result = await self.session.scalars(
            text("""
            SELECT payload FROM workbench_session_events
            WHERE session_id=:session AND event_type='agent/localPermission'
                AND payload->>'id'=:report
        """),
            {"session": session_id, "report": report_id},
        )
        return list(result)

    async def execution_source(
        self, session_id: str, event_id: str, owner: str
    ) -> dict | None:
        # Resolve an original browser-visible receipt. Do not return messages,
        # prompts, connection details or arguments in this projection.
        result = await self.session.execute(
            text(f"""
                SELECT e.event_type AS type, e.attempt_id, e.task_id, e.payload->'agent_dispatch' AS assignment,
                    e.payload->>'human_role' AS human_role, e.payload->>'ai_role' AS ai_role,
                    e.payload->>'role' AS role, e.payload->>'step_id' AS step_id,
                    e.payload->>'request_id' AS request_id,
                    e.payload->>'command_id' AS command_id, e.payload#>>'{{turn,id}}' AS turn_id,
                    e.payload#>>'{{turn,model}}' AS model, e.payload#>>'{{turn,modelProvider}}' AS provider,
                    e.payload->>'thread_id' AS thread_id, s.agent_target,
                    e.payload->'execution_tools' AS enabled_tools,
                    CASE WHEN e.event_type='attempt/opened' THEN (
                       SELECT CASE WHEN prior.event_type<>'agent/paused' THEN prior.payload->'agent_dispatch' END
                       FROM workbench_session_events prior
                       WHERE prior.session_id=e.session_id AND prior.task_id=e.task_id AND prior.cursor<e.cursor
                         AND prior.event_type IN ('task/received','agent/assigned','agent/paused')
                         AND prior.kind='task'
                         AND 1 = (SELECT count(*) FROM workbench_session_events start
                           WHERE start.session_id=e.session_id AND start.task_id=e.task_id
                             AND start.kind='task' AND start.event_type='task/received'
                             AND start.cursor<=prior.cursor AND start.payload->>'human_role'='per_step'
                             AND start.payload->>'ai_role'='per_step')
                       ORDER BY prior.cursor DESC LIMIT 1
                    ) END AS task_dispatch,
                    (SELECT original.payload->'agent_dispatch' FROM workbench_turn_requests req
                     JOIN workbench_session_events original ON original.session_id=req.session_id
                         AND original.cursor=req.cursor AND original.event_type='turn/requested'
                     WHERE req.session_id=e.session_id AND req.owner_actor_id=:owner
                       AND req.request_id=e.payload->>'request_id' AND req.command_id::text=e.payload->>'command_id'
                       AND original.payload->>'command_id'=req.command_id::text
                       AND original.payload->>'request_id'=req.request_id) AS original,
                    (SELECT count(*) FROM workbench_session_events other
                     WHERE other.session_id=e.session_id AND other.event_type=e.event_type AND
                      CASE WHEN e.event_type='attempt/opened' THEN other.attempt_id=e.attempt_id
                           ELSE other.payload->>'request_id'=e.payload->>'request_id' END) AS matches
                FROM workbench_session_events e JOIN workbench_sessions s ON s.id=e.session_id
                WHERE e.id=:event AND e.session_id=:session AND s.owner_actor_id=:owner
                    AND {visible_browser_event()} AND (
                       (e.event_type='turn/accepted' AND e.kind='turn' AND e.task_id IS NULL
                        AND e.attempt_id IS NULL AND e.payload->>'by'='user')
                       OR (e.event_type='attempt/opened' AND e.kind='task'
                           AND e.payload->>'attempt_id'=e.attempt_id::text AND e.task_id IS NOT NULL))
            """),
            {"session": session_id, "event": event_id, "owner": owner},
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def native_change_events(
        self, session_id: str, thread: str, turn: str, item: str
    ) -> list[dict[str, Any]]:
        result = await self.session.execute(
            text("""
                SELECT e.event_type AS type, e.payload
                FROM workbench_session_events e
                WHERE e.session_id=:sid AND e.kind='item'
                  AND e.payload->>'threadId'=:thread AND e.payload->>'turnId'=:turn
                  AND ((e.event_type IN ('item/started','item/completed')
                       AND e.payload#>>'{item,id}'=:item)
                    OR (e.event_type='item/fileChange/patchUpdated' AND e.payload->>'itemId'=:item))
                ORDER BY e.cursor LIMIT 65
            """),
            {"sid": session_id, "thread": thread, "turn": turn, "item": item},
        )
        return [dict(row) for row in result.mappings()]

    async def file_version_events(
        self, session_id: str, event_id: str
    ) -> list[dict[str, Any]]:
        # Read a single snapshot. A thread can contain many turns and the same
        # native turn id may also occur in a different thread.
        rows = await self.session.execute(
            text(f"""
                WITH original AS (
                    SELECT e.id, e.session_id, e.payload->>'threadId' AS thread,
                           e.payload->>'turnId' AS turn
                    FROM workbench_session_events e
                    WHERE e.session_id=:sid AND e.id=:source AND e.kind='item'
                      AND e.event_type='item/completed' AND e.payload#>>'{{item,type}}'='fileChange'
                      AND {visible_browser_event()}
                )
                SELECT e.id::text AS id,e.cursor,e.event_type AS type,e.payload,e.task_id,e.attempt_id
                FROM original o JOIN workbench_session_events e ON e.session_id=o.session_id
                WHERE (e.id=o.id OR (
                    e.payload->>'threadId'=o.thread
                    AND coalesce(e.payload->>'turnId', e.payload#>>'{{turn,id}}')=o.turn
                    AND (e.event_type IN ('turn/diff/updated','turn/completed')
                      OR (e.event_type='item/completed' AND e.payload#>>'{{item,type}}'='fileChange'))
                )) AND {visible_browser_event()}
                ORDER BY (e.id=o.id) DESC,e.cursor LIMIT 129
            """),
            {"sid": session_id, "source": event_id},
        )
        return [dict(row) for row in rows.mappings()]

    async def task_file_origins(
        self, task_id: str, *, owner_actor_id: str
    ) -> list[dict[str, str]]:
        # The native host sends item notifications before or after bind_turn.
        # Resolve from durable records on read, never from the current wheel.
        # A reported file change does not prove a write on the paired device.
        rows = await self.session.execute(
            text(f"""
                WITH target AS (
                    SELECT t.id, t.session_id FROM workbench_tasks t
                    JOIN workbench_sessions s ON s.id=t.session_id
                    WHERE t.id=:task AND t.owner_actor_id=:owner AND s.owner_actor_id=:owner
                      AND NOT {hidden_task("t")} AND NOT {hidden_session("s")}
                      AND s.archived_at IS NULL
                      AND (s.project_id IS NULL OR EXISTS (
                          SELECT FROM workbench_projects p WHERE p.id=s.project_id
                            AND p.owner_actor_id=:owner))
                ), changes AS (
                    SELECT e.id, e.session_id, e.cursor, e.task_id, e.attempt_id,
                        e.payload->>'threadId' AS thread, e.payload->>'turnId' AS turn,
                        e.payload#>>'{{item,status}}' AS status,
                        count(*) OVER (PARTITION BY e.session_id,e.payload->>'threadId',
                            e.payload->>'turnId',e.payload#>>'{{item,id}}') AS copies
                    FROM workbench_session_events e JOIN target t ON t.session_id=e.session_id
                    WHERE e.event_type='item/completed' AND e.kind='item'
                      AND e.payload#>>'{{item,type}}'='fileChange'
                      AND jsonb_typeof(e.payload#>'{{item,id}}')='string'
                      AND e.payload#>>'{{item,id}}'<>''
                      AND jsonb_typeof(e.payload->'turnId')='string'
                      AND jsonb_typeof(e.payload->'threadId')='string'
                      AND {visible_browser_event()}
                )
                SELECT c.id AS change_id, opened.id AS opening_id, a.id AS attempt_id
                FROM target t JOIN changes c ON c.session_id=t.session_id
                JOIN workbench_attempts a ON a.task_id=t.id AND a.session_id=t.session_id
                  AND a.thread_id=c.thread AND a.thread_id<>''
                  AND (a.refs->>'runtime_turn_id'=c.turn OR a.turn_ids ? c.turn)
                JOIN workbench_session_events opened ON opened.session_id=t.session_id
                  AND opened.task_id=t.id AND opened.attempt_id=a.id
                  AND opened.kind='task' AND opened.event_type='attempt/opened'
                  AND opened.payload->>'attempt_id'=a.id::text
                  AND opened.payload->'agent_dispatch'=a.refs->'agent_dispatch'
                  AND opened.cursor<c.cursor
                WHERE c.turn<>'' AND c.copies=1 AND c.status='completed'
                  AND (c.task_id IS NULL OR c.task_id=t.id)
                  AND (c.attempt_id IS NULL OR c.attempt_id=a.id)
                  AND jsonb_typeof(a.refs->'agent_dispatch')='object'
                  AND NOT (a.refs ? 'instruction_quote')
                  AND (a.refs->>'runtime_turn_id' IS NULL OR a.refs->>'runtime_turn_id'=c.turn)
                  AND (a.turn_ids='[]'::jsonb OR a.turn_ids=jsonb_build_array(c.turn))
                  AND NOT EXISTS (SELECT FROM workbench_session_events x
                    WHERE x.session_id=t.session_id AND (
                       (x.event_type='attempt/opened' AND x.attempt_id=a.id AND x.id<>opened.id)
                       OR (x.event_type='turn/accepted' AND x.payload#>>'{{turn,id}}'=c.turn
                           AND {_possibly_same_thread("x", "c.thread")})))
                  AND NOT EXISTS (SELECT FROM workbench_attempts b
                    WHERE b.session_id=t.session_id AND b.id<>a.id AND (b.thread_id IS NULL OR b.thread_id=c.thread)
                      AND (b.refs->>'runtime_turn_id'=c.turn OR b.turn_ids ? c.turn))
                ORDER BY c.cursor
            """),
            {"task": task_id, "owner": owner_actor_id},
        )
        return [{k: str(v) for k, v in row.items()} for row in rows.mappings()]

    async def execution_observations(
        self,
        session_id: str,
        turn_id: str,
        thread_id: str | None,
        *,
        after_cursor: int = 0,
    ) -> list[dict]:
        if not thread_id:
            return []
        # One unambiguous work item must own the turn. An old attempt can
        # carry the settled id even when no separate runtime binding exists.
        result = await self.session.execute(
            text(f"""
                WITH sources AS (
                    SELECT id FROM workbench_session_events ack
                    WHERE session_id=:session AND event_type='turn/accepted'
                      AND payload#>>'{{turn,id}}'=:turn AND {_possibly_same_thread("ack", ":thread")}
                    UNION ALL
                    SELECT id FROM workbench_attempts WHERE session_id=:session AND (thread_id IS NULL OR thread_id=:thread)
                      AND (refs->>'runtime_turn_id'=:turn OR turn_ids ? :turn)
                )
                SELECT e.id::text AS event_id, e.event_type AS type, e.payload->>'threadId' AS thread_id,
                    e.payload#>>'{{turn,model}}' AS model,
                    e.payload#>>'{{turn,modelProvider}}' AS provider,
                    e.payload->>'reported_family' AS family,
                    CASE WHEN e.payload#>>'{{item,type}}'='mcpToolCall' THEN 'tool'
                         ELSE e.payload->>'registry_action' END AS action,
                    e.payload#>>'{{item,id}}' AS item_id,
                    e.payload->'cost'->'call_tokens' AS tokens
                FROM workbench_session_events e
                WHERE (SELECT count(*) FROM sources)=1 AND e.session_id=:session
                  AND e.cursor>:after_cursor
                  AND {_same_turn("e", ":thread", ":turn")}
                  AND {visible_browser_event()} AND (
                   (e.event_type IN ('turn/started','turn/completed') AND e.payload#>>'{{turn,id}}'=:turn)
                   OR (e.event_type IN ('thread/tokenUsage/updated','item/completed')
                       AND e.payload->>'turnId'=:turn))
                ORDER BY e.cursor LIMIT 1001
            """),
            {
                "session": session_id,
                "thread": thread_id,
                "turn": turn_id,
                "after_cursor": after_cursor,
            },
        )
        return [dict(row) for row in result.mappings()]

    async def list_record_events(
        self, *, session_id: str, types: tuple[str, ...], visible_only: bool = False
    ) -> list[dict[str, Any]]:
        """一段对话里指定种类的全部事件，按先后。不分页：分页在记录上做，不在事件上做。"""
        r = await self.session.execute(
            text(f"""select id, session_id, cursor, kind, event_type as type, payload, task_id, attempt_id, created_at
                    from workbench_session_events e
                    where session_id = :s and event_type = any(:types)
                    {("and " + visible_browser_event()) if self.browser_view or visible_only else ""} order by cursor asc"""),
            {"s": session_id, "types": list(types)},
        )
        return [_event(m) for m in r.mappings().all()]

    async def latest_call_event(
        self, call: dict, event_type: str, *, before: int | None = None
    ) -> dict[str, Any] | None:
        sql = """select payload from workbench_session_events
                 where task_id = :task and attempt_id = :attempt and event_type = :type
                   and payload->>'call_id' = :call"""
        params = {
            "task": call["task_id"],
            "attempt": call["attempt_id"],
            "type": event_type,
            "call": str(call["id"]),
        }
        if before is not None:
            sql += " and cursor < :before"
            params["before"] = before
        return await self.session.scalar(
            text(sql + " order by cursor desc limit 1"), params
        )

    async def latest_task_payload(
        self, task_id: str, event_type: str
    ) -> dict[str, Any] | None:
        return await self.session.scalar(
            text("""SELECT payload FROM workbench_session_events
                    WHERE task_id=:task AND event_type=:type ORDER BY cursor DESC LIMIT 1"""),
            {"task": task_id, "type": event_type},
        )

    async def list_task_events(
        self, task_id: str, *, types: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        """一个委托名下、指定种类的事件，按先后。步骤视图用：每一次验收的结果记在这里。"""
        r = await self.session.execute(
            text("""select id, session_id, cursor, kind, event_type as type, payload, task_id, attempt_id, created_at
                    from workbench_session_events
                    where task_id = :t and event_type = any(:types) order by cursor asc"""),
            {"t": task_id, "types": list(types)},
        )
        return [_event(m) for m in r.mappings().all()]

    async def list_turn_items(
        self, *, session_id: str, turn_ids: list[str]
    ) -> list[dict[str, Any]]:
        """这几轮里做完的动作（查询、命令）。Codex 发来的事件不带委托编号，按轮次找。"""
        if not turn_ids:
            return []
        r = await self.session.execute(
            text("""select id, session_id, cursor, kind, event_type as type, payload, task_id, attempt_id, created_at
                    from workbench_session_events
                    where session_id = :s and event_type = 'item/completed'
                      and payload->>'turnId' = any(:turns)
                      and payload->'item'->>'type' in ('mcpToolCall', 'commandExecution')
                    order by cursor asc"""),
            {"s": session_id, "turns": list(turn_ids)},
        )
        return [_event(m) for m in r.mappings().all()]
