"""An installation owns a current pointer. Readers pinned to an asset retain its bytes."""

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.infrastructure.workbench.owner_visibility import hidden_session, hidden_task
from app.infrastructure.workbench.skill_checks import SkillChecks


class SkillVersions(SkillChecks):
    session: AsyncSession

    async def skill_write_lock(self, owner):
        await self.session.execute(
            text(
                "SELECT pg_advisory_xact_lock(hashtextextended('skill-import:' || CAST(:owner AS text),0))"
            ),
            {"owner": owner},
        )

    async def skill_editions(self, owner, asset_id=None, *, lock=False):
        if lock:
            await self.skill_write_lock(owner)
        result = await self.session.execute(
            text(
                """
                SELECT a.id::text id,a.name,a.status,a.revision,a.detail,a.created_at,
                    i.id::text installation_id,i.revision installation_revision,
                    i.current_id::text current_id,i.source_url,i.tracking,i.checked_at,i.check_issue,i.last_success,
                    i.observed_commit,i.observed_digest
                FROM workbench_skill_installations i
                JOIN workbench_skill_versions v ON v.installation_id=i.id
                JOIN workbench_capability_assets a ON a.id=v.asset_id
                JOIN workbench_capability_assets root ON root.id=i.id
                WHERE root.owner_actor_id=:owner AND a.owner_actor_id=:owner
                  AND a.kind='skill' AND root.kind='skill'
                  AND a.status<>'disconnected' AND root.status<>'disconnected'
            """
                + (
                    " AND i.id=(SELECT installation_id FROM workbench_skill_versions WHERE asset_id=:asset)"
                    if asset_id
                    else " AND i.current_id=a.id"
                )
                + " ORDER BY a.id"
                + (" FOR UPDATE OF i,a" if lock else "")
            ),
            {"owner": owner, "asset": asset_id},
        )
        items = [dict(r) for r in result.mappings()]
        if asset_id and not any(i["id"] == str(asset_id) for i in items):
            raise NotFound("Skill installation not found")
        return items

    async def register_skill_version(
        self, owner, asset_id, installation=None, url=None
    ):
        params = dict(
            owner=owner, asset=asset_id, installation=installation or asset_id, url=url
        )
        result = await self.session.scalar(
            text("""
            INSERT INTO workbench_skill_versions(asset_id,installation_id)
            SELECT a.id,r.id FROM workbench_capability_assets a,workbench_capability_assets r
            WHERE a.id=:asset AND r.id=:installation AND a.owner_actor_id=:owner AND r.owner_actor_id=:owner
              AND a.kind='skill' AND r.kind='skill' AND a.status='active' AND r.status='active'
            RETURNING asset_id
        """),
            params,
        )
        if result is None:
            raise StaleStateVersion("Review the installed Skill")
        if installation is None:
            await self.session.execute(
                text("""
                INSERT INTO workbench_skill_installations(id,current_id,source_url,tracking,due_at)
                VALUES (:installation,:asset,:url,cast(:url AS text) IS NOT NULL,CASE WHEN cast(:url AS text) IS NOT NULL THEN clock_timestamp() END)
            """),
                params,
            )

    async def decide_skill(
        self, owner, current, asset_id, operation, action, proof, evidence
    ):
        result = await self.session.scalar(
            text("""
            WITH changed AS (
                UPDATE workbench_skill_installations i
                SET current_id=:asset,revision=i.revision+1,updated_at=clock_timestamp(),
                    tracking=CASE WHEN :action IN ('remove','unfollow') THEN false
                                  WHEN :action='follow' THEN true ELSE i.tracking END,
                    checking=NULL,
                    due_at=CASE WHEN :action IN ('remove','unfollow') THEN NULL
                                WHEN i.tracking OR :action='follow' THEN clock_timestamp() END
                FROM workbench_capability_assets a
                WHERE i.id=:installation AND i.current_id=:previous AND i.revision=:revision
                  AND a.id=:asset AND a.owner_actor_id=:owner
                RETURNING i.id,i.revision
            )
            INSERT INTO workbench_skill_decisions
                (installation_id,revision,operation_id,owner_actor_id,action,previous_id,asset_id,proof,evidence)
            SELECT id,revision,:operation,:owner,:action,:previous,:asset,:proof,CAST(:evidence AS jsonb)
            FROM changed RETURNING revision
        """),
            dict(
                owner=owner,
                asset=asset_id,
                previous=current["id"],
                installation=current["installation_id"],
                revision=current["installation_revision"],
                operation=operation,
                action=action,
                proof=proof,
                evidence=json.dumps(evidence),
            ),
        )
        if result is None:
            raise StaleStateVersion("Review the current Skill again")
        return result

    async def skill_references(self, owner, installation):
        from app.domain.workbench.states import TASK_TERMINAL

        params = {
            "owner": owner,
            "installation": installation,
            "terminal": [s.value for s in TASK_TERMINAL],
        }
        editions = """WITH editions AS (
            SELECT a.id,a.detail->>'version' AS version
            FROM workbench_capability_assets a JOIN workbench_skill_versions v ON a.id=v.asset_id
            WHERE a.kind='skill' AND a.owner_actor_id=:owner AND v.installation_id=:installation
        ) """
        sessions = await self.session.execute(
            text(
                editions
                + """
            SELECT s.id session_id,s.title,e.id asset_id,e.version,coalesce(c.detail->>'skill_mode','explicit') AS mode
            FROM workbench_capability_selections c JOIN workbench_sessions s ON c.session_id=s.id
            JOIN editions e ON jsonb_exists(c.detail->'skills',e.id::text)
            WHERE c.owner_actor_id=:owner AND s.owner_actor_id=:owner
            ORDER BY s.id,e.id
        """
            ),
            params,
        )
        methods = await self.session.execute(
            text(
                editions
                + """
            SELECT m.method_id,m.version method_version,
              m.document#>>'{draft,definition,capability_declaration,title}' title,e.id asset_id,e.version
            FROM workbench_formal_methods m JOIN editions e
              ON m.document#>>'{draft,source,asset_id}'=e.id::text
            WHERE m.owner_actor_id=:owner
            UNION
            SELECT b.method_id,b.version,m.document#>>'{draft,definition,capability_declaration,title}',e.id,e.version
            FROM workbench_incubation_tool_bindings b JOIN editions e ON b.asset_id=e.id
            LEFT JOIN workbench_formal_methods m ON m.method_id=b.method_id AND m.version=b.version
                 AND m.digest=b.digest AND m.owner_actor_id=:owner
            WHERE b.owner_actor_id=:owner
            ORDER BY 1,2,4
        """
            ),
            params,
        )
        # Narrow to live, owner-visible tasks before expanding decision history.
        # Withdrawals keep their old Skill IDs for audit. Filter after choosing
        # the latest decision per context so they cannot revive the prior grant.
        selected = await self.session.execute(
            text(
                editions
                + f"""
            SELECT t.id,t.session_id,t.current_step,t.state,t.active_attempt_id,
                   t.accepted_plan_version,t.profile_id,t.profile_version,
                   t.pack_source,t.pack_digest,t.pack_snapshot,t.original_input,
                   a.step_id AS attempt_step,a.status AS attempt_status,a.refs AS attempt_refs,
                   selected.bindings
            FROM workbench_tasks t
            JOIN workbench_sessions s ON s.id=t.session_id AND s.owner_actor_id=t.owner_actor_id
                AND s.project_id IS NOT DISTINCT FROM t.project_id AND s.active_task_id=t.id
            LEFT JOIN workbench_attempts a ON a.id=t.active_attempt_id
                AND a.task_id=t.id AND a.session_id=t.session_id
            JOIN LATERAL (
                SELECT jsonb_object_agg(c.key,c.value) AS bindings
                FROM (
                    SELECT DISTINCT ON (b.key) b.key,b.value
                    FROM workbench_task_resource_decisions d
                    CROSS JOIN LATERAL jsonb_each(d.bindings) b
                    WHERE d.task_id=t.id AND d.actor_id=:owner
                    ORDER BY b.key,d.revision DESC
                ) c
                WHERE c.value->>'action' IN ('grant','reconsider')
                  AND EXISTS (SELECT FROM editions e
                              WHERE jsonb_exists(c.value->'skills',e.id::text))
            ) selected ON selected.bindings IS NOT NULL
            WHERE t.owner_actor_id=:owner AND t.state<>ALL(CAST(:terminal AS text[]))
              AND t.cancel_requested_at IS NULL AND s.archived_at IS NULL AND s.wheel<>'user'
              AND NOT {hidden_task("t")} AND NOT {hidden_session("s")}
            ORDER BY t.id
        """
            ),
            params,
        )
        formal = await self.session.execute(
            text(
                editions
                + """
            SELECT t.id,t.session_id,t.pack_source,t.pack_digest,t.pack_snapshot,
                   t.current_step,t.execution_policy,t.active_attempt_id
            FROM workbench_tasks t
            JOIN workbench_sessions s ON s.id=t.session_id AND s.owner_actor_id=t.owner_actor_id
                AND s.project_id IS NOT DISTINCT FROM t.project_id
            WHERE t.owner_actor_id=:owner AND t.state<>ALL(CAST(:terminal AS text[]))
              AND t.cancel_requested_at IS NULL
              AND (t.pack_source='formal-expert' OR (t.pack_source='formal-test' AND EXISTS (
                SELECT FROM workbench_test_cases c JOIN workbench_test_runs r ON r.run_id=c.run_id
                JOIN auth_user u ON u.subject=r.owner_subject AND u.id=t.owner_actor_id
                WHERE c.task_id=t.id AND c.session_id=t.session_id AND r.caller='knowlab'
                  AND r.run_id::text=t.pack_snapshot->>'run_id'
              )))
              AND EXISTS (
                SELECT FROM editions e WHERE t.pack_snapshot#>>'{draft,source,asset_id}'=e.id::text
                    OR jsonb_exists(jsonb_path_query_array(t.pack_snapshot,'$.dependencies[*].draft.source.asset_id'),e.id::text)
                    OR jsonb_exists(jsonb_path_query_array(t.pack_snapshot,'$.bindings[*].source.asset_id'),e.id::text)
                    OR jsonb_exists(jsonb_path_query_array(t.pack_snapshot,'$.slot_sources.*.asset_id'),e.id::text)
              )
            ORDER BY t.id
        """
            ),
            params,
        )
        return {
            name: [dict(r) for r in result.mappings()]
            for name, result in (
                ("sessions", sessions),
                ("methods", methods),
                ("selected", selected),
                ("formal", formal),
            )
        }

    async def skill_calls(self, owner, installation, ids=None, *, active_attempts=()):
        rows = await self.session.execute(
            text(
                """
            SELECT c.task_id,c.session_id,c.id call_id,p.step_id::text step,c.status,
                a.id asset_id,a.detail->>'version' AS version
            FROM workbench_calls c
            JOIN workbench_skill_versions v ON v.asset_id=c.source_asset_id
                OR v.asset_id::text=c.detail#>>'{skill_basis,skill_id}'
                OR v.asset_id::text=c.detail#>>'{program_turn,skill,skill_id}'
            JOIN workbench_capability_assets a ON a.id=v.asset_id
            LEFT JOIN workbench_attempts p ON p.id=c.attempt_id AND p.session_id=c.session_id
            WHERE c.owner_actor_id=:owner AND a.owner_actor_id=:owner AND v.installation_id=:installation
        """
                + (
                    """ AND (c.status IN ('awaiting_approval','pending_dispatch','dispatching','unknown')
                        OR (c.kind='tool' AND p.task_id=c.task_id AND p.id=ANY(CAST(:active AS uuid[]))))"""
                    if ids is None
                    else " AND c.id=ANY(CAST(:ids AS uuid[]))"
                )
                + " ORDER BY c.id"
            ),
            {
                "owner": owner,
                "installation": installation,
                "ids": ids,
                "active": list(active_attempts),
            },
        )
        return [dict(r) for r in rows.mappings()]

    async def skill_decision(self, owner, operation):
        result = await self.session.execute(
            text("""
            SELECT * FROM workbench_skill_decisions WHERE owner_actor_id=:owner AND operation_id=:operation
        """),
            {"owner": owner, "operation": operation},
        )
        return result.mappings().one_or_none()

    async def change_skill_status(self, owner, installation, previous, status):
        updated = await self.session.execute(
            text("""
            UPDATE workbench_capability_assets a
            SET status=:status,revision=revision+1,updated_at=clock_timestamp()
            FROM workbench_skill_versions v WHERE v.asset_id=a.id AND v.installation_id=:installation
              AND a.owner_actor_id=:owner AND kind='skill' AND a.status=:previous
            RETURNING a.id
        """),
            dict(
                status=status, previous=previous, owner=owner, installation=installation
            ),
        )
        return {str(x) for x in updated.scalars()}
