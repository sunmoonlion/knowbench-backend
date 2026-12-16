"""Method authorization is runtime authority, not a second execution ledger."""

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import StaleStateVersion


class AuthorizationRepositoryMixin:
    session: AsyncSession

    async def method_authorization(self, owner, call_id, *, lock=False):
        result = await self.session.execute(
            text(
                """SELECT document FROM workbench_method_authorizations
                WHERE owner_actor_id=:owner AND call_id=:id"""
                + (" FOR UPDATE" if lock else "")
            ),
            {"owner": owner, "id": call_id},
        )
        return result.scalar_one_or_none()

    async def save_method_authorization(self, owner, session_id, document, *, previous):
        params = {
            "owner": owner,
            "session": session_id,
            "id": document["call_id"],
            "revision": document["revision"],
            "document": json.dumps(document),
            "previous": previous,
        }
        if previous == 0:
            statement = """INSERT INTO workbench_method_authorizations
                (call_id,owner_actor_id,session_id,revision,document)
                SELECT c.id,:owner,:session,:revision,cast(:document as jsonb)
                FROM workbench_calls c
                WHERE c.id=:id AND c.owner_actor_id=:owner AND c.session_id=:session
                  AND c.kind='method'
                ON CONFLICT(call_id) DO NOTHING RETURNING call_id"""
        else:
            statement = """UPDATE workbench_method_authorizations
                SET revision=:revision,document=cast(:document as jsonb),updated_at=now()
                WHERE call_id=:id AND owner_actor_id=:owner AND session_id=:session
                  AND revision=:previous RETURNING call_id"""
        result = await self.session.execute(text(statement), params)
        if result.scalar_one_or_none() is None:
            raise StaleStateVersion("method authorization changed")

    async def resource_decisions(self, owner, task_id, *, operation_id=None):
        """Decision history of this task's owner. No writes on display or recovery."""
        result = await self.session.execute(
            text("""
            SELECT d.request_digest,d.receipt,d.bindings,d.revision
              FROM workbench_task_resource_decisions d
              JOIN workbench_tasks t ON t.id=d.task_id
             WHERE t.owner_actor_id=:owner AND d.actor_id=:owner AND t.id=:task
               AND (cast(:operation as uuid) IS NULL OR d.operation_id=:operation)
             ORDER BY d.revision"""),
            {"owner": owner, "task": task_id, "operation": operation_id},
        )
        return [dict(row) for row in result.mappings()]

    async def record_resource_decision(
        self, owner, task_id, *, request_digest, receipt, bindings
    ):
        """The caller has locked the task and rechecked the offered scopes."""
        result = await self.session.execute(
            text("""
            INSERT INTO workbench_task_resource_decisions
                (operation_id,task_id,actor_id,revision,request_digest,receipt,bindings)
            SELECT :operation,t.id,t.owner_actor_id,:revision,:digest,
                   cast(:receipt as jsonb),cast(:bindings as jsonb)
              FROM workbench_tasks t
             WHERE t.id=:task AND t.owner_actor_id=:owner
            ON CONFLICT DO NOTHING RETURNING operation_id"""),
            dict(
                operation=receipt["operation_id"],
                task=task_id,
                owner=owner,
                revision=receipt["revision"],
                digest=request_digest,
                receipt=json.dumps(receipt),
                bindings=json.dumps(bindings),
            ),
        )
        if result.scalar_one_or_none() is None:
            raise StaleStateVersion("Resource decision has changed")

    async def pending_resource_wait(self, task_id, request_id):
        """A locked task serialises creation, partial decisions and entering a step."""
        row = (
            (
                await self.session.execute(
                    text("""
            SELECT i.id,i.kind,i.prompt,i.target_state_version
            FROM workbench_interactions i
            JOIN workbench_tasks t ON t.id=i.task_id AND t.session_id=i.session_id
            JOIN workbench_sessions s ON s.id=i.session_id AND s.owner_actor_id=t.owner_actor_id
            WHERE t.id=:task AND i.status='pending' AND i.audience='owner'
              AND i.kind='resource_permission'
              AND i.prompt->'subject'->>'resource_request_id'=:request
              AND (i.expires_at IS NULL OR i.expires_at>statement_timestamp())
            FOR UPDATE OF i
        """),
                    {"task": task_id, "request": request_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row else None

    async def retarget_resource_wait(
        self, task_id, interaction_id, *, prompt, target, previous
    ):
        updated = await self.session.execute(
            text("""
            UPDATE workbench_interactions
            SET prompt=cast(:prompt AS jsonb),target_state_version=:target
            WHERE id=:iid AND task_id=:task AND status='pending' AND audience='owner'
                AND kind='resource_permission'
                AND prompt->'subject'->>'resource_request_id'=:request
                AND target_state_version IS NOT DISTINCT FROM cast(:previous AS bigint)
            RETURNING id
        """),
            {
                "task": task_id,
                "iid": interaction_id,
                "prompt": json.dumps(prompt),
                "request": prompt["subject"]["resource_request_id"],
                "target": target,
                "previous": previous,
            },
        )
        if not updated.scalar_one_or_none():
            raise StaleStateVersion("The pending resource request changed")
