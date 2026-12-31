"""Single-record workspace reads. Authorize the owner in SQL before taking a lock."""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.organization_delivery import Account
from app.domain.workbench.errors import NotFound, TestManagedInKnowlab
from app.infrastructure.workbench.owner_visibility import (
    internal_or_retired_session,
    internal_or_retired_task,
    session_view,
    task_projection,
    task_row,
    trial_session,
    trial_task,
)


class WorkspaceLookups:
    session: AsyncSession
    browser_view: bool

    async def _workspace_row(
        self,
        kind: Literal["project", "session", "task", "environment", "sandbox"],
        key: str,
        owner: str | None,
        for_update: bool,
        *,
        visible_only: bool = False,
    ) -> dict[str, Any]:
        try:
            record_id = UUID(str(key))
        except ValueError:
            raise NotFound(f"{kind} not found", **{f"{kind}_id": key}) from None

        # All identifiers and expressions come from the repository. Bind both IDs.
        if kind == "session":
            table, projection = "workbench_sessions s", "s.*"
            trial = trial_session("s") if self.browser_view else None
            excluded = (
                internal_or_retired_session("s")
                if self.browser_view or visible_only
                else None
            )
        elif kind == "task":
            table, projection = (
                "workbench_tasks t",
                task_projection(self.browser_view and not for_update),
            )
            trial = trial_task("t") if self.browser_view else None
            excluded = internal_or_retired_task("t") if self.browser_view else None
        elif kind == "project":
            table, projection = "workbench_projects p", "p.*"
            trial = "p.purpose = 'knowlab-test'" if self.browser_view else None
            excluded = None
        else:
            table = {
                "environment": "workbench_environments",
                "sandbox": "workbench_sandboxes",
            }[kind]
            projection = "*"
            trial = excluded = None

        if trial:
            projection += f", {trial} AS managed_trial"
        sql = f"SELECT {projection} FROM {table} WHERE id=:id"
        params: dict[str, Any] = {"id": record_id}
        if owner is not None:
            # The primary key selects a single candidate. Keep the exact actor match.
            sql += " AND owner_actor_id::text=:owner"
            params["owner"] = owner
        if excluded:
            sql += f" AND NOT {excluded}"
        if for_update:
            # Event writers holding the cursor lock must still be able to reference a session.
            sql += " FOR NO KEY UPDATE" if kind == "session" else " FOR UPDATE"
        found = (await self.session.execute(text(sql), params)).mappings().first()
        if found is None:
            raise NotFound(f"{kind} not found", **{f"{kind}_id": key})
        row = dict(found)
        if row.pop("managed_trial", False):
            raise TestManagedInKnowlab("Manage this test in knowlab")
        return row

    async def get_project(
        self,
        project_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
    ) -> dict[str, Any]:
        return await self._workspace_row(
            "project", project_id, owner_actor_id, for_update
        )

    async def get_session(
        self,
        session_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
        visible_only: bool = False,
    ) -> dict[str, Any]:
        row = await self._workspace_row(
            "session", session_id, owner_actor_id, for_update, visible_only=visible_only
        )
        return session_view(row)

    async def get_task(
        self,
        task_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
    ) -> dict[str, Any]:
        row = await self._workspace_row("task", task_id, owner_actor_id, for_update)
        return task_row(row)

    async def get_environment(
        self,
        environment_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
    ) -> dict[str, Any]:
        return await self._workspace_row(
            "environment", environment_id, owner_actor_id, for_update
        )

    async def get_sandbox(
        self,
        sandbox_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
    ) -> dict[str, Any]:
        return await self._workspace_row(
            "sandbox", sandbox_id, owner_actor_id, for_update
        )

    async def organization_owner(self, account: Account) -> str | None:
        user = await self.session.scalar(
            text("""
            SELECT id FROM auth_user WHERE issuer=:iss AND subject=:sub
               AND active AND surface='web' FOR SHARE
        """),
            dict(iss=account.issuer, sub=account.subject),
        )
        return str(user) if user else None

    async def organization_task(self, operation: UUID) -> dict[str, Any] | None:
        task = await self.session.scalar(
            text("""
            SELECT id FROM workbench_tasks
             WHERE pack_source='library-organize' AND idempotency_key=:op
        """),
            dict(op=str(operation)),
        )
        return await self.get_task(str(task)) if task else None

    async def actor_for_subject(self, subject: str) -> str | None:
        r = await self.session.execute(
            text("select id from auth_user where subject = :s"),
            {"s": subject},
        )
        found = r.scalar_one_or_none()
        return None if found is None else str(found)

    async def subject_of_actor(self, actor_id: str) -> str | None:
        r = await self.session.execute(
            text("select subject from auth_user where id = :a"), {"a": actor_id}
        )
        row = r.first()
        return str(row[0]) if row else None
