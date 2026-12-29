"""Conversation choices. Consume one-turn choices only with their accepted runtime scope."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.capabilities import DiscoverySettings, default_selection
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.operation_defaults import initial_operations
from app.domain.workbench.tool_operations import OperationCatalog
from app.infrastructure.workbench.action_projection import row
from app.infrastructure.workbench.conversation_programs import initial_programs


class TurnSelection:
    default_catalog: OperationCatalog
    session: AsyncSession
    discovery_settings: Callable[..., Awaitable[DiscoverySettings]]
    connection_defaults: Callable[..., Awaitable[dict]]
    capability_assets: Callable[..., Awaitable[list]]
    get_session: Callable[..., Awaitable[dict[str, Any]]]

    async def capability_context_exists(self, owner, session_id):
        from app.domain.workbench.operation_needs import HELPER

        # Metadata-only fast path. Prior runtime state must still be reconciled,
        # even after all assets have been disabled or removed.
        return bool(
            (
                await self.session.execute(
                    text("""SELECT
            EXISTS (SELECT 1 FROM workbench_capability_assets WHERE owner_actor_id=:o)
            OR EXISTS (SELECT 1 FROM workbench_capability_selections
                WHERE session_id=:s AND owner_actor_id=:o AND (runtime <> '{}'::jsonb OR jsonb_array_length(detail->'programs')>0))
            OR EXISTS(SELECT 1 FROM workbench_registry_service_functions f
                JOIN workbench_sessions s ON s.id=:s AND s.owner_actor_id=:o
                WHERE f.provider='knowbench' AND f.name=:helper AND s.kind IN ('chat','work')
                AND s.wheel='user' AND s.archived_at IS NULL)"""),
                    {"o": owner, "s": session_id, "helper": HELPER},
                )
            ).scalar_one()
        )

    async def capability_initialize(self, owner, session_id, kind):
        settings = await self.discovery_settings(owner)
        records = (
            await self.connection_defaults(owner) if kind in ("chat", "work") else {}
        )
        assets = (
            await self.capability_assets(owner, current_only=True)
            if kind in ("chat", "work")
            else []
        )
        operations = initial_operations(self.default_catalog, assets, records, kind)
        detail = default_selection(assets, kind, settings, operations)
        if kind in ("chat", "work"):
            detail["programs"], unavailable = await initial_programs(
                self.session, owner, kind
            )
            detail["default_issues"].extend(unavailable)
        initialized = await self.session.scalar(
            text("""INSERT INTO workbench_capability_selections
            (session_id,owner_actor_id,detail)
            SELECT id,owner_actor_id,cast(:d as jsonb) FROM workbench_sessions
            WHERE id=:s AND owner_actor_id=:o RETURNING session_id"""),
            {"s": session_id, "o": owner, "d": json.dumps(detail)},
        )

        if initialized is None:
            raise NotFound("Session not found")

    async def capability_selection(self, owner, session_id, *, lock=False):
        await self.get_session(session_id, owner_actor_id=owner)
        await self.session.execute(
            text("""INSERT INTO workbench_capability_selections(session_id,owner_actor_id)
          VALUES (:s,:o) ON CONFLICT DO NOTHING"""),
            {"s": session_id, "o": owner},
        )
        result = (
            (
                await self.session.execute(
                    text(
                        "SELECT * FROM workbench_capability_selections WHERE session_id=:s AND owner_actor_id=:o"
                        + (" FOR UPDATE" if lock else "")
                    ),
                    {"s": session_id, "o": owner},
                )
            )
            .mappings()
            .one()
        )
        return row(result)

    async def capability_save_selection(self, owner, session_id, revision, detail):
        result = (
            (
                await self.session.execute(
                    text("""UPDATE workbench_capability_selections SET revision=revision+1,detail=cast(:d as jsonb),updated_at=now()
          WHERE session_id=:s AND owner_actor_id=:o AND revision=:r RETURNING *"""),
                    {
                        "s": session_id,
                        "o": owner,
                        "r": revision,
                        "d": json.dumps(detail),
                    },
                )
            )
            .mappings()
            .first()
        )
        if not result:
            raise StaleStateVersion("selection changed; reload before saving")
        return row(result)

    async def thread_context_report(self, owner, session_id, thread_id):
        return await self.session.scalar(
            text("""
                SELECT coalesce(e.payload->'tokenUsage',e.payload->'usage')
                  FROM workbench_session_events e
                  JOIN workbench_sessions s ON s.id=e.session_id
                 WHERE s.owner_actor_id=:owner AND s.id=:sid AND s.thread_id=:thread
                   AND e.event_type='thread/tokenUsage/updated'
                   AND e.payload->>'threadId'=:thread
                 ORDER BY e.cursor DESC LIMIT 1
            """),
            {"owner": owner, "sid": session_id, "thread": thread_id},
        )

    async def capability_runtime(self, owner, session_id, runtime):
        await self.session.execute(
            text(
                "UPDATE workbench_capability_selections SET runtime=cast(:r as jsonb) WHERE session_id=:s AND owner_actor_id=:o"
            ),
            {"s": session_id, "o": owner, "r": json.dumps(runtime)},
        )

    async def capability_runtime_by_session(self, session_id):
        r = (
            (
                await self.session.execute(
                    text(
                        "SELECT * FROM workbench_capability_selections WHERE session_id=:s"
                    ),
                    {"s": session_id},
                )
            )
            .mappings()
            .first()
        )
        return row(r) if r else None

    async def capability_runtime_event(
        self, session_id, scope, turn_id, *, started, aborted=False, inventory=None
    ):
        # Late events must never overwrite a newer preparation's token or scope.
        patch = (
            {"status": "applied", "turn_id": turn_id}
            if started
            else {"status": "completed", "aborted": aborted}
        )
        if started and inventory is not None:
            patch["mounted"] = inventory
        if started:
            await self.apply_prepared_selection(session_id, scope, patch)
            return
        await self.session.execute(
            text("""
                UPDATE workbench_capability_selections
                SET runtime=runtime || cast(:patch as jsonb)
                WHERE session_id=:s AND runtime->>'turn_id'=:t
                  AND runtime->>'status'='applied'
            """),
            {"s": session_id, "t": turn_id, "patch": json.dumps(patch)},
        )

    async def lock_capability_sandbox_scope(self, sandbox_id):
        # Match task cancellation and capability actions: Task -> Session ->
        # scope/interaction/call. Stable ordering also serializes bulk recovery.
        await self.session.execute(
            text("""SELECT t.id FROM workbench_tasks t
                JOIN workbench_sessions s ON s.id=t.session_id
                WHERE s.sandbox_id=:sandbox ORDER BY t.id FOR NO KEY UPDATE OF t"""),
            {"sandbox": sandbox_id},
        )
        await self.session.execute(
            text(
                "SELECT id FROM workbench_sessions WHERE sandbox_id=:sandbox ORDER BY id FOR NO KEY UPDATE"
            ),
            {"sandbox": sandbox_id},
        )

    async def capability_revoke_sandbox(self, sandbox_id):
        # A new runner/transport cannot prove continuity of an old turn. Close
        # its authority before accepting more requests, including Skill reads.
        await self.lock_capability_sandbox_scope(sandbox_id)
        await self.session.execute(
            text("""UPDATE workbench_capability_selections c
                SET runtime=(runtime - 'gateway_hash') || cast(:patch as jsonb)
                FROM workbench_sessions s
                WHERE c.session_id=s.id AND s.sandbox_id=:sandbox
                AND c.runtime->>'status' IN ('prepared','applied','completed')"""),
            {
                "sandbox": sandbox_id,
                "patch": json.dumps({"status": "completed", "aborted": True}),
            },
        )

    async def apply_prepared_selection(self, session_id, scope, patch):
        # Match under lock and consume only the one-turn pins in this runtime.
        # Advancing both revisions keeps the active turn eligible but prevents
        # open editors from putting consumed pins back on their next save.
        await self.session.execute(
            text("""
                WITH current_turn AS MATERIALIZED (
                    SELECT session_id, detail, runtime, revision FROM workbench_capability_selections
                    WHERE session_id=:sid AND runtime->>'status'='prepared'
                      AND runtime->>'scope_id'=:scope FOR UPDATE
                ), retained AS (
                    SELECT session_id, COALESCE((
                        SELECT jsonb_agg(pick ORDER BY i)
                        FROM jsonb_array_elements(detail->'programs') WITH ORDINALITY p(pick,i)
                        WHERE NOT (pick->>'scope'='turn'
                            AND runtime->'programs' @> jsonb_build_array(pick))
                    ),'[]'::jsonb) AS kept
                    FROM current_turn
                    WHERE runtime->>'selection_revision'=revision::text
                      AND runtime->'programs' @> '[{"scope":"turn"}]'::jsonb
                )
                UPDATE workbench_capability_selections c
                SET runtime=c.runtime || cast(:patch AS jsonb) ||
                        CASE WHEN r.kept IS NULL THEN '{}'::jsonb
                             ELSE jsonb_build_object('selection_revision',c.revision+1) END,
                    detail=CASE WHEN r.kept IS NULL THEN c.detail
                             ELSE jsonb_set(c.detail,'{programs}',r.kept) END,
                    revision=c.revision + (r.kept IS NOT NULL)::int,
                    updated_at=CASE WHEN r.kept IS NULL THEN c.updated_at ELSE now() END
                FROM current_turn t LEFT JOIN retained r ON r.session_id=t.session_id
                    AND r.kept<>t.detail->'programs'
                WHERE c.session_id=t.session_id
            """),
            dict(sid=session_id, scope=scope, patch=json.dumps(patch)),
        )
