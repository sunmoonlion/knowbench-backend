"""Read only the owner's non-trial evidence. Never fetch account credentials or program text."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.workbench.owner_visibility import hidden_session, hidden_task


class ResourceGrantsRepository:
    session: AsyncSession

    async def grant_registrations(self, owner):
        return (
            (
                await self.session.execute(
                    text("""
            SELECT source_id,version,kind,name,withdrawn_at,disabled_at,
                   registered_at,control_changed_at,
                   program_contract->'entrypoint' AS program_entry,
                   program_contract->'alternatives' AS alternatives
            FROM workbench_registry_sources WHERE owner_actor_id=:owner
        """),
                    {"owner": owner},
                )
            )
            .mappings()
            .all()
        )

    async def grant_tasks(self, owner, task_id):

        result = await self.session.execute(
            text(f"""
            SELECT t.id
            FROM workbench_tasks t JOIN workbench_sessions s ON s.id=t.session_id
            WHERE t.owner_actor_id=:owner AND s.owner_actor_id=:owner
             AND (cast(:task as uuid) IS NULL OR t.id=:task)
             AND NOT {hidden_session("s")} AND NOT {hidden_task("t")}
             AND (s.project_id IS NULL OR EXISTS(SELECT FROM workbench_projects p
                  WHERE p.id=s.project_id AND p.owner_actor_id=:owner AND p.purpose<>'knowlab-test'))
             AND (t.pack_source='formal-expert'
               OR EXISTS(SELECT FROM workbench_task_resource_decisions d
                          WHERE d.task_id=t.id AND d.actor_id=:owner)
               OR EXISTS(SELECT FROM workbench_session_events e WHERE e.task_id=t.id
                  AND e.session_id=s.id AND e.event_type='method/permissionsConfirmed')
               OR EXISTS(SELECT FROM workbench_interactions i WHERE i.task_id=t.id AND i.session_id=s.id
                        AND i.kind='resource_permission' AND i.status='pending'))
            ORDER BY t.id"""),
            {"owner": owner, "task": task_id},
        )
        return result.scalars().all()

    async def grant_reads(self, owner, task_id):

        result = await self.session.execute(
            text(f"""
          SELECT c.id::text id, c.source_asset_id, c.session_id::text session_id,c.task_id,c.status,c.read_scope_until,
                 c.read_revoked_at,c.read_scope_key,c.digest,c.interaction_id::text interaction_id,c.detail->'operation' AS op,
                 c.detail->>'purpose' AS purpose,c.detail->>'account_label' AS account,
                 c.detail->>'revision' AS version,c.detail->>'selection_revision' AS selected,
                 c.detail->>'connection_name' AS name,c.detail#>>'{{tool,name}}' AS entry,
                 c.detail#>>'{{method,decision_id}}' AS decision,c.detail#>>'{{method,context}}' AS context,
                 i.consumed_at AS approved_at,sel.revision AS current_selection,s.archived_at,t.state AS task_state
          FROM workbench_calls c JOIN workbench_sessions s ON c.session_id=s.id AND s.owner_actor_id=:owner
          LEFT JOIN workbench_tasks t ON t.id=c.task_id AND t.owner_actor_id=:owner AND t.session_id=s.id
          JOIN workbench_interactions i ON i.id=c.interaction_id AND i.session_id=s.id AND i.responded_by=:owner AND i.status='consumed'
          LEFT JOIN workbench_capability_selections sel ON sel.session_id=s.id AND sel.owner_actor_id=:owner
          WHERE c.owner_actor_id=:owner AND c.origin='managed' AND c.kind='tool'
           AND c.read_scope_until IS NOT NULL AND c.read_scope_key IS NOT NULL
           AND (cast(:task AS uuid) IS NULL OR c.task_id=:task)
           AND NOT {hidden_session("s")} AND (c.task_id IS NULL OR (t.id IS NOT NULL AND NOT {hidden_task("t")}))
           AND (s.project_id IS NULL OR EXISTS(SELECT FROM workbench_projects p
                WHERE p.id=s.project_id AND p.owner_actor_id=:owner AND p.purpose<>'knowlab-test'))
        """),
            {"owner": owner, "task": task_id},
        )
        return result.mappings().all()

    async def session_method_grants(self, owner):

        result = await self.session.execute(
            text(f"""
            SELECT c.session_id,c.status, c.source_asset_id,c.parent_call_id,
                   c.detail->>'account_label' AS account,c.detail->>'connection_name' AS name,
                   c.detail#>>'{{operation,effect}}' AS effect,
                   c.detail#>'{{operation,formal_execution_cost}}' AS cost_terms,
                   e.created_at,e.payload->'authorization' AS original,a.document AS current
            FROM workbench_calls c JOIN workbench_sessions s ON s.id=c.session_id AND s.owner_actor_id=:owner
            JOIN workbench_calls parent ON parent.id=c.parent_call_id AND parent.owner_actor_id=:owner
                AND parent.session_id=s.id AND parent.task_id IS NULL AND parent.kind='method'
            JOIN workbench_session_events e ON e.session_id=s.id AND e.task_id IS NULL
                AND e.event_type='method/permissionsConfirmed'
                AND e.payload->>'call_id'=c.id::text AND e.payload->>'interaction_id'=c.interaction_id::text
                AND e.payload#>>'{{authorization,call_id}}'=parent.id::text
                AND e.payload->>'context'=c.digest
            LEFT JOIN workbench_method_authorizations a ON a.call_id=parent.id
                AND a.session_id=s.id AND a.owner_actor_id=:owner
            WHERE c.owner_actor_id=:owner AND c.kind='tool' AND c.task_id IS NULL
                AND c.detail->>'execution_kind'='formal_method_model' AND NOT {hidden_session("s")}
                AND (s.project_id IS NULL OR EXISTS(SELECT FROM workbench_projects p
                WHERE p.id=s.project_id AND p.owner_actor_id=:owner AND p.purpose<>'knowlab-test'))
        """),
            {"owner": owner},
        )
        return result.mappings().all()
