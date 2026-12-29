from __future__ import annotations

import hashlib
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import (
    NotFound,
    StaleStateVersion,
)
from app.domain.workbench.tokens import token_hash
from app.infrastructure.workbench.owner_visibility import (
    ACTIONABLE,
    owner_wait,
)
from app.infrastructure.workbench.transaction_support import _j


class InteractionRecords:
    session: AsyncSession
    browser_view: bool

    async def insert_interaction(
        self,
        *,
        session_id: str,
        task_id: str | None,
        attempt_id: str | None,
        kind: str,
        prompt: dict,
        subject_digest: str | None,
        token: str,
        target_state_version: int | None,
        expires_at,
    ) -> str:
        iid = str(uuid.uuid4())
        await self.session.execute(
            text("""insert into workbench_interactions (id, session_id, task_id, attempt_id, kind, prompt, subject_digest, token_hash, target_state_version, expires_at)
                    values (:id, :s, :t, :a, :k, cast(:p as jsonb), :d, :h, :v, :e)"""),
            {
                "id": iid,
                "s": session_id,
                "t": task_id,
                "a": attempt_id,
                "k": kind,
                "p": _j(prompt),
                "d": subject_digest,
                "h": token_hash(token),
                "v": target_state_version,
                "e": expires_at,
            },
        )
        return iid

    async def get_interaction(
        self,
        interaction_id: str,
        *,
        for_update: bool = False,
        owner_actor_id: str | None = None,
    ) -> dict[str, Any]:
        owner_filter = ""
        params = {"id": interaction_id}
        if owner_actor_id is not None:
            owner_filter = " AND EXISTS (SELECT 1 FROM workbench_sessions s WHERE s.id = workbench_interactions.session_id AND s.owner_actor_id = :owner)"
            params["owner"] = owner_actor_id
        r = await self.session.execute(
            text(
                "select * from workbench_interactions where id = :id"
                + owner_filter
                + (
                    " and " + owner_wait("workbench_interactions", self.browser_view)
                    if self.browser_view or owner_actor_id is not None
                    else ""
                )
                + (" for update" if for_update else "")
            ),
            params,
        )
        row = r.mappings().first()
        if row is None:
            raise NotFound("interaction not found", interaction_id=interaction_id)
        return dict(row)

    async def list_interactions(
        self, *, session_id: str, status: str | None = "pending"
    ) -> list[dict[str, Any]]:
        sql = (
            "select * from workbench_interactions i where session_id = :s"
            + (" and " + owner_wait("i", True) if self.browser_view else "")
            + (" and status = :st" if status else "")
            + (
                " and (i.expires_at is null or i.expires_at > now())"
                if status == "pending"
                else ""
            )
            + " order by created_at"
        )
        r = await self.session.execute(text(sql), {"s": session_id, "st": status})
        return [dict(m) for m in r.mappings().all()]

    async def owner_interaction_page(
        self,
        *,
        owner_actor_id: str,
        status: str | None,
        limit: int,
        after: str | None,
        expert_only: bool,
    ) -> dict[str, Any]:
        """One snapshot for the cursor, badges and exact set of distinct waits."""
        conditions = ["s.owner_actor_id=:owner", owner_wait("i", self.browser_view)]
        if self.browser_view and status == "pending":
            conditions.append(ACTIONABLE)
        params: dict[str, Any] = {"owner": owner_actor_id, "after": after, "n": limit}
        if status:
            conditions.append("i.status=:status")
            params["status"] = status
        if status == "pending":
            conditions.append(
                "(i.expires_at is null or i.expires_at>statement_timestamp())"
            )
        if expert_only:
            conditions.append("i.task_id is not null")
        # Rank only keys, never aggregate prompts, answers or tokens into the totals.
        result = await self.session.execute(
            text(f"""
                with visible as (
                    select i.id, s.project_id, i.task_id,
                        row_number() over (
                            order by i.expires_at nulls last, i.created_at, i.id
                        ) as pos
                    from workbench_interactions i
                    join workbench_sessions s on s.id=i.session_id
                    where {" and ".join(conditions)}
                ), totals as (
                    select count(*) as total,
                        case when cast(:after as uuid) is null then 0
                             else max(pos) filter (where id=cast(:after as uuid)) end as anchor,
                        (select jsonb_object_agg(project_id, n) from (
                            select project_id, count(*) n from visible
                            where project_id is not null group by project_id
                        ) projects) as counts,
                        array_agg(distinct task_id) filter (where task_id is not null) as tasks
                    from visible
                )
                select i.id, i.session_id, i.task_id, i.attempt_id, i.kind, i.status,
                       i.prompt, i.target_state_version, i.expires_at, i.created_at,
                       total, anchor, case when pos is null or pos=anchor+1 then counts end as counts,
                       case when pos is null or pos=anchor+1 then tasks end as tasks
                from totals
                left join visible v on v.pos > anchor and v.pos <= anchor+:n
                left join workbench_interactions i on i.id=v.id
                order by pos
            """),
            params,
        )
        records = result.mappings().all()
        first = records[0]
        if first["anchor"] is None:
            raise StaleStateVersion("Reload pending actions")
        rows = [
            {
                k: v
                for k, v in record.items()
                if k not in {"total", "anchor", "counts", "tasks"}
            }
            for record in records
            if record["id"] is not None
        ]
        more = first["anchor"] + len(rows) < first["total"]
        return {
            "rows": rows,
            "total": first["total"],
            "project_counts": first["counts"] or {},
            "next": str(rows[-1]["id"]) if more else None,
            "task_ids": {str(t) for t in first["tasks"] or ()},
        }

    async def interaction_opened_cursor(
        self, *, session_id: str, interaction_id: str
    ) -> int | None:
        r = await self.session.execute(
            text("""select cursor from workbench_session_events
                    where session_id = :s and event_type = 'interaction/opened'
                      and payload->>'interaction_id' = :i order by cursor limit 1"""),
            {"s": session_id, "i": interaction_id},
        )
        found = r.scalar_one_or_none()
        return None if found is None else int(found)

    async def expire_session_wait(
        self, *, session_id: str, interaction_id: str, token: str
    ) -> bool:
        row = await self.session.scalar(
            text("""
            update workbench_interactions set status='expired', consumed_at=now()
            where id=:id and session_id=:session and task_id is null
                and status='pending' and token_hash=:digest returning id
        """),
            {"id": interaction_id, "session": session_id, "digest": token_hash(token)},
        )
        return row is not None

    async def task_waits(self, task_id: str) -> list[dict[str, Any]]:
        rows = await self.session.execute(
            text("""select id, session_id, task_id, attempt_id, audience, target_state_version,
                           kind, prompt->'subject'->>'request_id' as request_id,
                           prompt->'subject'->>'capability_call_id' as capability_call_id,
                           prompt->'subject'->>'threadId' as thread_id,
                           prompt->'subject'->>'turnId' as turn_id
                    from workbench_interactions where task_id=:task and status='pending'
                      and (kind<>'resource_permission' or target_state_version is not null)
                    order by created_at, id for update"""),
            {"task": task_id},
        )
        return [dict(row) for row in rows.mappings()]

    async def point_to_wait(
        self, task_id: str, *, version: int, interaction_id: str, waiting_reason: str
    ) -> None:
        # A display pointer isn't an authorization or a new revision. Every
        # remaining decision still addresses the same immutable turn.
        result = await self.session.execute(
            text("""update workbench_tasks t
                    set active_interaction_id=:iid, waiting_reason=:reason
                    where t.id=:task and state='WAITING' and state_version=:version
                      and exists (select 1 from workbench_interactions i
                          where i.id=:iid and i.task_id=t.id and i.session_id=t.session_id
                            and i.status='pending' and i.target_state_version=:version)
                    returning t.id"""),
            {
                "task": task_id,
                "version": version,
                "iid": interaction_id,
                "reason": waiting_reason,
            },
        )
        if result.scalar_one_or_none() is None:
            raise StaleStateVersion("the remaining request changed", task_id=task_id)

    async def consume_interaction(
        self, interaction_id: str, *, response: dict, responded_by: str
    ) -> bool:
        """原子消费：只有 pending 且未过期的那一行会被改；返回是否消费成功。"""
        r = await self.session.execute(
            text(f"""update workbench_interactions set status = 'consumed', response = cast(:r as jsonb), consumed_at = now(), responded_by = :by
                    where id = :id and status = 'pending' and (expires_at is null or expires_at > statement_timestamp())
                      and {owner_wait("workbench_interactions", self.browser_view)}
                      and exists (select 1 from workbench_sessions s where s.id=workbench_interactions.session_id
                        and s.owner_actor_id=:by)
                    returning id"""),
            {"r": _j(response), "by": responded_by, "id": interaction_id},
        )
        return r.scalar_one_or_none() is not None

    async def cancel_pending_interactions(
        self, *, task_id: str, reason: str, attempt_id: str | None = None
    ) -> int:
        r = await self.session.execute(
            text("""update workbench_interactions set status = 'cancelled', response = cast(:r as jsonb), consumed_at = now()
                    where task_id = :t and status = 'pending'
                    and (cast(:attempt as uuid) is null or attempt_id=:attempt) returning id"""),
            {"r": _j({"cancelled": reason}), "t": task_id, "attempt": attempt_id},
        )
        return len(r.all())

    # ---------- artifacts ----------
    async def put_artifact(
        self,
        *,
        task_id: str,
        attempt_id: str | None,
        name: str,
        kind: str,
        content: Any,
        workspace_path: str | None = None,
        workspace_sha256: str | None = None,
    ) -> dict[str, Any]:
        body = _j(content)
        digest = hashlib.sha256(body.encode()).hexdigest()
        await self.session.execute(
            text("select pg_advisory_xact_lock(hashtextextended(:k, 2))"),
            {"k": f"{task_id}:{name}"},
        )
        r = await self.session.execute(
            text(
                "select coalesce(max(version), 0) + 1 from workbench_artifacts where task_id = :t and name = :n"
            ),
            {"t": task_id, "n": name},
        )
        version = int(r.scalar_one())
        aid = str(uuid.uuid4())
        await self.session.execute(
            text("""insert into workbench_artifacts (id, task_id, attempt_id, name, version, kind, content, digest, workspace_path, workspace_sha256)
                    values (:id, :t, :a, :n, :v, :k, cast(:c as jsonb), :d, :w, :sha)"""),
            {
                "id": aid,
                "t": task_id,
                "a": attempt_id,
                "n": name,
                "v": version,
                "k": kind,
                "c": body,
                "d": digest,
                "w": workspace_path,
                "sha": workspace_sha256,
            },
        )
        return {
            "id": aid,
            "task_id": task_id,
            "name": name,
            "version": version,
            "kind": kind,
            "digest": digest,
        }

    async def get_artifact(
        self, *, task_id: str, name: str, version: int | None = None
    ) -> dict[str, Any] | None:
        sql = "select * from workbench_artifacts where task_id = :t and name = :n" + (
            " and version = :v" if version else " order by version desc limit 1"
        )
        r = await self.session.execute(
            text(sql), {"t": task_id, "n": name, "v": version}
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def list_artifacts(self, task_id: str) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                "select id, task_id, attempt_id, name, version, kind, digest, workspace_path, created_at from workbench_artifacts where task_id = :t order by name, version"
            ),
            {"t": task_id},
        )
        return [dict(m) for m in r.mappings().all()]

    async def artifact_contents(self, task_id: str) -> dict[str, Any]:
        """一个委托的全部交回物的内容，按交回物的编号取。每个版本都在，不只最新的。"""
        r = await self.session.execute(
            text("select id, content from workbench_artifacts where task_id = :t"),
            {"t": task_id},
        )
        return {str(m["id"]): m["content"] for m in r.mappings().all()}

    async def list_artifacts_with_content(self, task_id: str) -> list[dict[str, Any]]:
        """底稿页用：每个名字取最新版本，带内容。"""
        r = await self.session.execute(
            text(
                """select distinct on (name) id, task_id, attempt_id, name, version, kind, content, digest, workspace_path, workspace_sha256, created_at
                   from workbench_artifacts where task_id = :t order by name, version desc"""
            ),
            {"t": task_id},
        )
        return [dict(m) for m in r.mappings().all()]

    # ---------- 作为运行方跑分身测试（SDD 0027 §3.4）----------
    async def interaction_token(
        self, *, session_id: str, interaction_id: str
    ) -> str | None:
        r = await self.session.execute(
            text("""select payload->>'token' from workbench_session_events
                    where session_id = :s and event_type = 'interaction/opened'
                      and payload->>'interaction_id' = :i order by cursor limit 1"""),
            {"s": session_id, "i": interaction_id},
        )
        return r.scalar_one_or_none()
