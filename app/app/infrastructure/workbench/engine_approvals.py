from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.workbench.owner_visibility import (
    owner_wait,
)
from app.infrastructure.workbench.transaction_support import _j


class EngineApprovals:
    session: AsyncSession
    browser_view: bool

    async def reserve_native_grant(
        self, interaction_id: str, owner: str, scope: dict
    ) -> None:
        await self.session.execute(
            text("""insert into workbench_native_grants
                (id, granted_by, task_id, attempt_id, session_id, environment_id, scope)
                values (:id, :owner, :task_id, :attempt_id, :session_id, :environment_id, cast(:scope as jsonb))"""),
            {
                "id": interaction_id,
                "owner": owner,
                "scope": _j(scope),
                **{
                    k: scope[k]
                    for k in ("task_id", "attempt_id", "session_id", "environment_id")
                },
            },
        )

    async def matching_native_grant(self, owner: str, scope: dict) -> str | None:
        value = await self.session.scalar(
            text("""select id from workbench_native_grants
            where granted_by=:owner and task_id=:task and scope=cast(:scope as jsonb)
            and activated_at is not null and expired_at is null and revoked_at is null
            order by created_at,id limit 1 for update"""),
            {"owner": owner, "task": scope["task_id"], "scope": _j(scope)},
        )
        return str(value) if value else None

    async def native_grants(self, task_id: str, owner: str) -> list[dict]:
        rows = await self.session.execute(
            text("""select g.id,g.scope,g.created_at,g.activated_at,
            g.expired_at,g.revoked_at,a.request_id,a.summary->>'turnId' as turn_id,
            a.summary->>'itemId' as item_id, a.method
            from workbench_native_grants g join workbench_approval_log a on a.interaction_id=g.id
            where g.task_id=:task and g.granted_by=:owner and a.task_id=g.task_id
            order by g.created_at desc,g.id"""),
            {"task": task_id, "owner": owner},
        )
        return [dict(row) for row in rows.mappings()]

    async def revoke_native_grants(
        self, task_id: str, owner: str, ids: list[str]
    ) -> list[str]:
        # Revoke only the identifiers confirmed by this viewer, never later grants.
        rows = await self.session.execute(
            text("""update workbench_native_grants
            set revoked_at=clock_timestamp() where task_id=:task and granted_by=:owner
            and id=any(cast(:ids as uuid[])) and expired_at is null and revoked_at is null
            returning id"""),
            {"task": task_id, "owner": owner, "ids": ids},
        )
        return [str(row) for row in rows.scalars()]

    async def approval_receipt(
        self, interaction_id: str, owner: str
    ) -> dict[str, Any] | None:
        record = (
            (
                await self.session.execute(
                    text(f"""
        select c.id as call_id,c.status as call_state,a.sent_at,a.resolved_at,a.outcome,
               i.prompt->'subject'->>'approval_kind' as kind
          from workbench_interactions i
          join workbench_sessions s on s.id=i.session_id
          left join workbench_calls c on c.interaction_id=i.id and c.owner_actor_id=s.owner_actor_id
            and c.session_id=i.session_id and c.task_id is not distinct from i.task_id
            and c.attempt_id is not distinct from i.attempt_id and c.digest=i.subject_digest
            and c.origin='managed' and i.prompt->'subject'->>'capability_call_id'=c.id::text
            and i.prompt->'subject'->>'request_id' is null
          left join workbench_approval_log a on a.interaction_id=i.id and a.session_id=s.id
            and a.task_id is not distinct from i.task_id and a.channel_id is not null
            and a.request_id=i.prompt->'subject'->>'request_id' and a.source='user'
            and a.decision=i.response->>'decision'
         where i.id=:iid and i.status='consumed' and i.kind='tool_approval'
           and i.responded_by=:owner and s.owner_actor_id=:owner and {owner_wait("i", self.browser_view)}
         limit 2
        """),
                    {"iid": interaction_id, "owner": owner},
                )
            )
            .mappings()
            .all()
        )
        if len(record) != 1:
            return None
        row = record[0]
        if row["call_id"] and row["kind"] in (None, "business"):
            return {
                "kind": "business",
                "call_id": str(row["call_id"]),
                "status": row["call_state"],
            }
        if row["kind"] == "codex" and not row["call_id"]:
            return {
                "kind": "codex",
                "delivery": "resolved"
                if row["resolved_at"]
                else "sent"
                if row["sent_at"]
                else "submitted",
                "outcome": row["outcome"]
                if row["outcome"] in ("completed", "failed", "declined")
                else None,
            }
        return None

    async def native_dispatch(
        self, channel_id: str, rpc_id: Any, thread: str, turn: str
    ) -> bool:
        row = await self.session.scalar(
            text("""update workbench_approval_log
            set dispatch_at=clock_timestamp() where channel_id=:channel and rpc_id=cast(:rpc as jsonb)
            and dispatch_at is null and resolved_at is null and outcome_at is null
            and summary->>'threadId'=:thread and summary->>'turnId'=:turn returning id"""),
            {"channel": channel_id, "rpc": _j(rpc_id), "thread": thread, "turn": turn},
        )
        return row is not None

    async def native_reply_receipt(
        self,
        channel_id: str,
        rpc_id: Any,
        *,
        thread: str | None = None,
        resolved: bool = False,
    ) -> dict | None:
        column = "resolved_at" if resolved else "sent_at"
        row = (
            (
                await self.session.execute(
                    text(f"""update workbench_approval_log
            set {column}=clock_timestamp()
            where channel_id=:channel and rpc_id=cast(:rpc as jsonb) and dispatch_at is not null and {column} is null
            and summary->>'threadId'=:thread
            returning id,session_id,task_id,interaction_id,decision,summary->>'turnId' as turn_id"""),
                    {"channel": channel_id, "rpc": _j(rpc_id), "thread": thread},
                )
            )
            .mappings()
            .first()
        )
        if row and row["interaction_id"] and row["decision"] == "accept":
            await self.session.execute(
                text("""update workbench_native_grants g
                set activated_at=clock_timestamp() from workbench_approval_log a
                where g.id=:interaction and a.id=:log and a.interaction_id=g.id
                and a.resolved_at is not null and a.sent_at is not null
                and g.activated_at is null and g.revoked_at is null and g.expired_at is null"""),
                {"interaction": row["interaction_id"], "log": row["id"]},
            )
        return dict(row) if row else None

    async def native_operation_result(
        self,
        channel_id: str,
        session_id: str,
        thread: str,
        turn: str,
        item: str,
        method: str,
        status: str,
    ) -> None:
        await self.session.execute(
            text("""update workbench_approval_log
            set outcome=:status, outcome_at=clock_timestamp()
            where channel_id=:channel and session_id=:sid and method=:method
            and summary->>'threadId'=:thread and summary->>'turnId'=:turn
            and summary->>'itemId'=:item and outcome_at is null"""),
            {
                "status": status,
                "channel": channel_id,
                "sid": session_id,
                "thread": thread,
                "turn": turn,
                "item": item,
                "method": method,
            },
        )

    async def log_approval(
        self,
        *,
        session_id: str,
        task_id: str | None,
        request_id: str,
        method: str,
        summary: dict,
        decision: str,
        source: str,
        interaction_id: str | None = None,
        wheel: str | None = None,
        step_id: str | None = None,
        channel_id: str | None = None,
        rpc_id: Any = None,
    ) -> None:
        await self.session.execute(
            text("""insert into workbench_approval_log (session_id, task_id, request_id, method, summary, decision, source, interaction_id, wheel, step_id, channel_id, rpc_id)
                    values (:s, :t, :r, :m, cast(:sm as jsonb), :d, :src, :i, :w, :st, :channel_id, cast(:rpc as jsonb))"""),
            {
                "s": session_id,
                "t": task_id,
                "r": request_id,
                "m": method,
                "sm": _j(summary),
                "d": decision,
                "src": source,
                "i": interaction_id,
                "w": wheel,
                "st": step_id,
                "channel_id": channel_id,
                "rpc": _j(rpc_id) if channel_id else None,
            },
        )

    # ---------- commands（网页接口 → runner） ----------

    async def list_approvals(
        self,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
        step_id: str | None = None,
    ) -> list[dict[str, Any]]:
        where, params = [], {}
        if session_id is not None:
            where.append("session_id = :s")
            params["s"] = session_id
        if task_id is not None:
            where.append("task_id = :t")
            params["t"] = task_id
        if step_id is not None:
            where.append("step_id = :st")
            params["st"] = step_id
        sql = "select id, session_id, task_id, step_id, wheel, request_id, method, summary, decision, source, interaction_id, created_at, dispatch_at, sent_at, resolved_at, outcome, outcome_at from workbench_approval_log"
        if where:
            sql += " where " + " and ".join(where)
        sql += " order by created_at, id"
        r = await self.session.execute(text(sql), params)
        return [
            {
                **dict(m),
                "id": str(m["id"]),
                "session_id": str(m["session_id"]),
                "task_id": str(m["task_id"]) if m["task_id"] else None,
                "interaction_id": str(m["interaction_id"])
                if m["interaction_id"]
                else None,
            }
            for m in r.mappings().all()
        ]
