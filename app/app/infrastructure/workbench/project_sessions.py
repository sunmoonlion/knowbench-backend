from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.workbench import ActivityPage
from app.application.workbench import collaboration_runtime
from app.domain.workbench.errors import (
    IdempotencyConflict,
    ProjectExists,
    StaleStateVersion,
)
from app.domain.workbench.projects import (
    is_windows_root,
    project_dir,
)
from app.infrastructure.workbench.command_scope import (
    _DISPATCH_HOLD,
    _SESSION_ROUTE,
    _event_thread,
    _same_turn,
)
from app.infrastructure.workbench.owner_visibility import (
    business_activity,
    hidden_session,
    session_view,
)


def _activity_query(sql: str, params: dict[str, Any], page: ActivityPage | None):
    sql = f"select * from ({sql}) listing"
    if page and page.before:
        sql += " where (activity_at, id) < (:at, :before_id)"
        params["at"], params["before_id"] = page.before
    sql += " order by activity_at desc, id desc"
    if page:
        sql += " limit :take"
        params["take"] = page.limit + 1
    return text(sql), params


def _activity_row(row: Any) -> dict[str, Any]:
    result = dict(row)
    result["last_active_at"] = result.pop("activity_at")
    return result


class ProjectSessions:
    session: AsyncSession
    browser_view: bool
    capability_initialize: Callable[..., Awaitable[None]]

    async def project_for_request(
        self, *, owner_actor_id: str, request_id: str
    ) -> dict[str, Any] | None:
        result = await self.session.execute(
            text("""
            select * from workbench_projects
            where owner_actor_id=:actor and creation_request_id=:request and purpose='user'
        """),
            {"actor": owner_actor_id, "request": request_id},
        )
        record = result.mappings().first()
        return dict(record) if record else None

    async def register_named_project(
        self, *, owner_actor_id: str, title: str, request_id: str, digest: str
    ) -> dict[str, Any]:
        # Concurrent callers wait at the unique key. A replay never renames,
        # restores or touches the original project's last activity.
        values = {
            "actor": owner_actor_id,
            "request": request_id,
            "digest": digest,
            "title": title,
        }
        inserted = await self.session.execute(
            text("""
            insert into workbench_projects
              (owner_actor_id,title,creation_request_id,creation_digest,environment_id,workspace_root,path)
            values (:actor,:title,:request,:digest,null,null,null)
            on conflict (owner_actor_id,creation_request_id) do nothing returning *
        """),
            values,
        )
        record = inserted.mappings().first()
        if record is None:
            previous = await self.project_for_request(
                owner_actor_id=owner_actor_id, request_id=request_id
            )
            if not previous or previous["creation_digest"] != digest:
                raise IdempotencyConflict("project request reused with another title")
            return previous
        return dict(record)

    async def bind_project_directory(
        self,
        project_id: str,
        *,
        owner_actor_id: str,
        environment_id: str,
        workspace_root: str,
        path: str,
    ) -> None:
        result = await self.session.execute(
            text("""
            update workbench_projects set environment_id=:env,workspace_root=:root,path=:path,
                directory_verified_at=clock_timestamp(), updated_at=now()
            where id=:id and owner_actor_id=:actor and archived_at is null and purpose='user'
              and (environment_id is null or
                   (environment_id=:env and workspace_root=:root and path=:path))
            returning id"""),
            {
                "id": project_id,
                "actor": owner_actor_id,
                "env": environment_id,
                "root": workspace_root,
                "path": path,
            },
        )
        if result.scalar_one_or_none() is None:
            raise StaleStateVersion("project directory changed")

    async def create_project(
        self,
        *,
        owner_actor_id: str,
        environment_id: str,
        workspace_root: str,
        path: str,
        title: str,
        purpose: str = "user",
    ) -> str:
        project_id = str(uuid.uuid4())
        try:
            # 保存点：撞上唯一索引时只回退这一句，调用方的事务还能接着用
            async with self.session.begin_nested():
                await self.session.execute(
                    text(
                        """insert into workbench_projects (id, owner_actor_id, environment_id, workspace_root, path, title, purpose)
                           values (:id, :o, :e, :r, :p, :t, :purpose)"""
                    ),
                    {
                        "id": project_id,
                        "o": owner_actor_id,
                        "e": environment_id,
                        "r": workspace_root,
                        "p": path,
                        "t": title,
                        "purpose": purpose,
                    },
                )
        except IntegrityError as exc:
            if "uq_workbench_projects_live_dir" in str(exc.orig):
                raise ProjectExists(
                    "a project already exists for this directory"
                ) from None
            raise
        return project_id

    async def find_project(
        self,
        *,
        owner_actor_id: str,
        environment_id: str,
        workspace_root: str,
        path: str,
    ) -> dict[str, Any] | None:
        # Use the full directory so overlapping authorised roots identify the same project.
        # POSIX treats a backslash as a name character; Windows folds separators and case.
        r = await self.session.execute(
            text("""
            select p.* from workbench_projects p
            cross join lateral (select workspace_root ~ '^[A-Za-z]:[/\\\\]'
                or left(workspace_root, 2) = repeat(chr(92), 2) as win) os
            cross join lateral (select case when win then translate(workspace_root, chr(92), '/')
                else workspace_root end as root) normalized
            cross join lateral (select rtrim(root, '/') ||
                case when path = '' then '' else '/' || path end as directory) full_path
            where owner_actor_id=:o and environment_id=:e and archived_at is null
              and (case when win then lower(directory) else directory end)=:directory
            order by created_at, id limit 1
        """),
            {
                "o": owner_actor_id,
                "e": environment_id,
                "directory": (
                    project_dir(workspace_root, path).replace(chr(92), "/").lower()
                    if is_windows_root(workspace_root)
                    else project_dir(workspace_root, path)
                ).rstrip("/"),
            },
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def list_projects(
        self,
        *,
        owner_actor_id: str,
        include_archived: bool = False,
        page: ActivityPage | None = None,
    ) -> list[dict[str, Any]]:
        sql = f"""select p.*, stats.conversations,
                  coalesce(stats.latest, p.created_at) as activity_at
            from workbench_projects p
            cross join lateral (
                select count(*) as conversations, max({business_activity(self.browser_view)}) as latest
                from workbench_sessions s where s.project_id=p.id
                and s.owner_actor_id=p.owner_actor_id and s.archived_at is null
                {"and not " + hidden_session("s") if self.browser_view else ""}
            ) stats where p.owner_actor_id=:o"""
        if self.browser_view:
            sql += " and p.purpose <> 'knowlab-test'"
        if not include_archived:
            sql += " and p.archived_at is null"
        stmt, params = _activity_query(sql, {"o": owner_actor_id}, page)
        rows = await self.session.execute(stmt, params)
        return [_activity_row(row) for row in rows.mappings()]

    async def update_project(
        self,
        project_id: str,
        *,
        title: str | None = None,
        archived: bool | None = None,
    ) -> None:
        try:
            async with self.session.begin_nested():
                if title is not None:
                    await self.session.execute(
                        text(
                            "update workbench_projects set title = :t, updated_at = now() where id = :id"
                        ),
                        {"t": title, "id": project_id},
                    )
                if archived is not None:
                    await self.session.execute(
                        text(
                            "update workbench_projects set archived_at = "
                            + ("now()" if archived else "null")
                            + ", updated_at = now() where id = :id"
                        ),
                        {"id": project_id},
                    )
        except IntegrityError as exc:
            if "uq_workbench_projects_live_dir" in str(exc.orig):
                raise ProjectExists(
                    "another project already uses this directory"
                ) from None
            raise

    # ---------- sessions ----------
    async def create_session(
        self,
        *,
        owner_actor_id: str,
        environment_id: str | None,
        sandbox_id: str,
        project_root: str | None,
        agent_target: str,
        kind: str,
        project_id: str | None = None,
        title: str | None = None,
        origin: str | None = None,
    ) -> str:
        sid = str(uuid.uuid4())
        await self.session.execute(
            text("""insert into workbench_sessions
                        (id, owner_actor_id, environment_id, sandbox_id, project_root,
                         kind, project_id, title, origin, agent_target,native_approval)
                    values (:id, :owner, :env, :sb, :root, :kind, :project, :title,
                            :origin, :agent_target, coalesce((SELECT approval_policy
                               FROM workbench_user_prefs WHERE owner_actor_id=:owner
                               AND approval_policy IN ('untrusted','on-request','never')),'on-request'))"""),
            {
                "id": sid,
                "owner": owner_actor_id,
                "env": environment_id,
                "sb": sandbox_id,
                "root": project_root,
                "agent_target": agent_target,
                "kind": kind,
                "project": project_id,
                "title": title,
                "origin": origin,
            },
        )
        await self.capability_initialize(
            owner_actor_id,
            sid,
            kind if origin in (None, "direct_answer") else "internal",
        )
        return sid

    async def attach_session_project(self, session_id: str, *, project_id: str) -> None:
        await self.session.execute(
            text(
                """update workbench_sessions set project_id = :p, environment_id=null,project_root=null, state_version=state_version+1,
                   last_active_at = now() where id = :id and project_id is null"""
            ),
            {"p": project_id, "id": session_id},
        )

    async def work_change_state(self, session_id: str, *, lock: bool) -> dict[str, Any]:
        # Take the same cursor lock as append_event after locking the conversation.
        if lock:
            await self.session.execute(
                text("select pg_advisory_xact_lock(hashtextextended(:s, 1))"),
                {"s": session_id},
            )
        result = await self.session.execute(
            text(f"""
            select coalesce((select max(cursor) from workbench_session_events where session_id=:s),0) as cursor,
                exists(select 1 from workbench_commands where session_id=:s and (status in ('pending','claimed') OR {
                _DISPATCH_HOLD
            }))
                or exists(select 1 from workbench_interactions where session_id=:s and status='pending')
                or exists(
                    select 1 from workbench_session_events started
                    where started.session_id=:s and started.event_type in ('turn/accepted','turn/started')
                    and not exists (
                        select 1 from workbench_session_events finished
                        where finished.session_id=started.session_id and finished.event_type='turn/completed'
                          and {
                _same_turn(
                    "finished",
                    _event_thread("started"),
                    "coalesce(started.payload->'turn'->>'id',started.payload->>'turnId')",
                )
            }
                    )
                ) as busy
        """),
            {"s": session_id},
        )
        return dict(result.mappings().one())

    async def start_session_work(
        self,
        session_id: str,
        *,
        project_id: str,
        environment_id: str,
        project_root: str,
        expected_revision: int,
    ) -> None:
        changed = await self.session.scalar(
            text("""
            update workbench_sessions set kind='work',project_id=:project,environment_id=:env,project_root=:root,
                state_version=state_version+1,last_active_at=now()
            where id=:sid and kind='chat' and state_version=:revision
                and (project_id is null or project_id=:project) and active_task_id is null
                and wheel='user' and archived_at is null
            returning state_version
        """),
            {
                "sid": session_id,
                "project": project_id,
                "env": environment_id,
                "root": project_root,
                "revision": expected_revision,
            },
        )
        if changed is None:
            raise StaleStateVersion("chat changed before work could start")

    async def set_session_title(self, session_id: str, title: str | None) -> None:
        await self.session.execute(
            text("update workbench_sessions set title = :t where id = :id"),
            {"t": title, "id": session_id},
        )

    async def set_session_title_if_empty(self, session_id: str, title: str) -> None:
        await self.session.execute(
            text(
                "update workbench_sessions set title = :t where id = :id and title is null"
            ),
            {"t": title, "id": session_id},
        )

    async def list_sessions(
        self,
        *,
        owner_actor_id: str,
        project_id: str | None = None,
        without_project: bool = False,
        include_archived: bool = False,
        page: ActivityPage | None = None,
    ) -> list[dict[str, Any]]:
        sql = f"""select s.*, {business_activity(self.browser_view)} as activity_at
               from workbench_sessions s
               left join workbench_projects p on p.id=s.project_id
               where s.owner_actor_id=:o and (s.project_id is null or p.owner_actor_id=:o)"""
        if self.browser_view:
            sql += " and not " + hidden_session("s")
            sql += " and (s.project_id is null or p.purpose <> 'knowlab-test')"
        if project_id is not None:
            sql += " and s.project_id=:p"
        if without_project:
            sql += " and s.project_id is null and s.kind='chat'"
        if not include_archived:
            sql += " and s.archived_at is null and p.archived_at is null"
        stmt, params = _activity_query(
            sql, {"o": owner_actor_id, "p": project_id}, page
        )
        rows = await self.session.execute(stmt, params)
        return [session_view(_activity_row(row)) for row in rows.mappings()]

    async def archive_session(self, session_id: str, *, archived: bool) -> None:
        """从工作台移除（或找回）一段对话：只改标记，历史与审批日志都留着。"""
        await self.session.execute(
            text(
                "update workbench_sessions set archived_at = "
                + ("now()" if archived else "null")
                + " where id = :id"
            ),
            {"id": session_id},
        )

    async def unused_thread(
        self, session_id: str, command_id: str, thread_id: str
    ) -> bool:
        """A missing empty shell may be replaced only for its first unsent question."""
        return bool(
            await self.session.scalar(
                text("""
            SELECT EXISTS (
                SELECT 1 FROM workbench_sessions s
                JOIN workbench_turn_requests r ON r.session_id=s.id AND r.owner_actor_id=s.owner_actor_id
                WHERE s.id=:sid AND s.thread_id=:thread AND s.wheel='user'
                  AND s.active_task_id IS NULL AND s.archived_at IS NULL
                  AND s.kind IN ('chat','work') AND s.state_version=r.session_revision
                  AND r.command_id=:command
                  AND NOT EXISTS (SELECT 1 FROM workbench_turn_requests prev
                      WHERE prev.session_id=s.id AND prev.command_id<>r.command_id)
                  AND NOT EXISTS (SELECT 1 FROM workbench_tasks WHERE session_id=s.id)
                  AND NOT EXISTS (SELECT 1 FROM workbench_interactions WHERE session_id=s.id)
                  AND NOT EXISTS (SELECT 1 FROM workbench_session_events e WHERE e.session_id=s.id
                      AND e.cursor<>r.cursor AND (e.event_type LIKE 'turn/%' OR e.event_type LIKE 'item/%'
                      OR e.event_type='command/verification_required'))
            )
        """),
                {"sid": session_id, "thread": thread_id, "command": command_id},
            )
        )

    async def set_session_thread(self, session_id: str, thread_id: str) -> None:
        if (
            not isinstance(thread_id, str)
            or not thread_id.strip()
            or len(thread_id) > 128
        ):
            raise StaleStateVersion("Invalid native thread")
        # Serialize the check across runners. A new statement after the lock
        # sees a concurrent winner and rejects competing bindings.
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": f"workbench.thread:{thread_id}"},
        )
        bound = await self.session.scalar(
            text(f"""
                UPDATE workbench_sessions s SET thread_id=:t
                WHERE s.id=:id AND s.agent_target=ANY(:targets)
                  AND {_SESSION_ROUTE}
                  AND NOT EXISTS (
                      SELECT 1 FROM workbench_sessions other
                      WHERE other.thread_id=:t AND other.id<>s.id
                  )
                RETURNING s.id
            """),
            {
                "t": thread_id,
                "id": session_id,
                "targets": list(collaboration_runtime.runtime.targets),
            },
        )
        if bound is None:
            raise StaleStateVersion("Native thread recipient changed or ambiguous")

    async def touch_session(self, session_id: str) -> None:
        await self.session.execute(
            text("update workbench_sessions set last_active_at = now() where id = :id"),
            {"id": session_id},
        )

    async def cas_session_wheel(
        self,
        session_id: str,
        *,
        expected_version: int,
        wheel: str,
        active_task_id: str | None,
    ) -> int:
        r = await self.session.execute(
            text("""update workbench_sessions set wheel = :w, active_task_id = :t, state_version = state_version + 1, last_active_at = now()
                    where id = :id and state_version = :v returning state_version"""),
            {"w": wheel, "t": active_task_id, "id": session_id, "v": expected_version},
        )
        v = r.scalar_one_or_none()
        if v is None:
            raise StaleStateVersion(
                "session changed concurrently", session_id=session_id
            )
        return int(v)

    async def set_knowbase_session(
        self, session_id: str, knowbase_session_id: str, expires_at: datetime
    ) -> None:
        await self.session.execute(
            text(
                """update workbench_sessions set knowbase_session_id = :k,
                   knowbase_session_expires_at = :e where id = :s"""
            ),
            {"s": session_id, "k": knowbase_session_id, "e": expires_at},
        )
