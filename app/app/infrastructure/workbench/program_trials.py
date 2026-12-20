"""Owner and revision scoped cursor over independently approved program trials."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import NotFound
from app.domain.workbench.program_drafts import DraftTarget
from app.infrastructure.workbench.owner_visibility import program_trial_scope


class ProgramTrials:
    session: AsyncSession

    async def program_trial(self, owner, pin, *, trial_id=None, before=None):
        # A history page displays one complete receipt. Never resolve a cursor
        # against another author or a different revision.
        if isinstance(pin, DraftTarget):
            scope = """pack_snapshot#>>'{source,draft_id}'=:draft_id
                AND pack_snapshot#>>'{source,revision}'=:revision
                AND pack_snapshot#>>'{source,stamp}'=:stamp"""
            params = dict(
                draft_id=str(pin.draft_id), revision=str(pin.revision), stamp=pin.stamp
            )
        else:
            scope = """pack_snapshot#>>'{source,source_id}'=:source
                AND pack_snapshot#>>'{source,version}'=:version"""
            params = dict(source=str(pin.source_id), version=str(pin.version))
        rows = (
            await self.session.execute(
                text(
                    """
            WITH matching AS NOT MATERIALIZED (
                SELECT t.id,t.idempotency_key,t.created_at FROM workbench_tasks t
                JOIN workbench_sessions s ON s.id=t.session_id
                WHERE t.owner_actor_id=:owner AND {scope}
                AND {target}
                AND pack_snapshot#>>'{source,digest}'=:digest
            )
            SELECT id,idempotency_key FROM matching
            WHERE (CAST(:pivot AS text) IS NULL OR (created_at,idempotency_key) <=
                (SELECT created_at,idempotency_key FROM matching WHERE idempotency_key=:pivot))
            ORDER BY created_at DESC,idempotency_key DESC LIMIT 3
        """.replace("{scope}", program_trial_scope("t", "s")).replace("{target}", scope)
                ),
                dict(
                    owner=owner,
                    **params,
                    digest=pin.digest,
                    pivot=str(trial_id or before) if trial_id or before else None,
                ),
            )
        ).all()
        if (trial_id or before) and not rows:
            raise NotFound("Trial not found")
        if before:
            rows = rows[1:]
        return (str(rows[0].id), len(rows) > 1) if rows else (None, False)
