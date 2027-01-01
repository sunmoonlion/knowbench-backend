"""Skill import receipts and short-lived packages share the installation transaction."""

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import IdempotencyConflict, StaleStateVersion
from app.infrastructure.workbench.skill_versions import SkillVersions


class SkillImports(SkillVersions):
    session: AsyncSession

    async def skill_import(self, owner, preview_id, *, lock=False):
        params = {"owner": owner, "preview": preview_id}
        if lock:
            # Serialize matching versions, confirmations and cancellation across tabs.
            await self.skill_write_lock(owner)
        result = await self.session.execute(
            text(
                """
            SELECT *, expires_at <= clock_timestamp() AS expired
            FROM workbench_skill_imports
            WHERE owner_actor_id=:owner AND preview_id=:preview
        """
                + (" FOR UPDATE" if lock else "")
            ),
            params,
        )
        return result.mappings().one_or_none()

    async def skill_suggestion(
        self, owner, preview_id, *, operation=None, basis=None, before=None
    ):
        # The personal ledger remains readable even if the preview has expired.
        args = {"owner": owner}
        clause = ""
        if preview_id:
            args["preview"] = str(preview_id)
            clause = " AND pack_snapshot->>'preview_id'=:preview"
        if operation:
            args["operation"] = str(operation)
            clause += " AND idempotency_key=:operation"
        elif basis:
            args["basis"] = basis
            clause += " AND pack_snapshot#>>'{request,basis}'=:basis"
        elif before:
            args["before"] = str(before)
            clause += """ AND (created_at,id)<(
                SELECT created_at,id FROM workbench_tasks WHERE owner_actor_id=:owner
                AND pack_source='skill-suggest' AND idempotency_key=:before)"""
        row = (
            (
                await self.session.execute(
                    text(
                        """
            SELECT * FROM workbench_tasks WHERE owner_actor_id=:owner
              AND pack_source='skill-suggest'
        """
                        + clause
                        + " ORDER BY created_at DESC,id DESC LIMIT 1"
                    ),
                    args,
                )
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row else None

    async def stage_skill_import(self, owner, preview_id, source_digest, data):
        params = {"owner": owner, "preview": preview_id}
        # A cancellation may arrive before a slow repository download finishes.
        prior = await self.skill_import(owner, preview_id, lock=True)
        if prior:
            if data is not None:
                if prior["source_digest"] != source_digest:
                    raise IdempotencyConflict("Skill preview changed or cancelled")
                return prior
            if prior["operation_id"]:
                raise StaleStateVersion("Check the installed Skill")
            await self.session.execute(
                text("""
                UPDATE workbench_skill_imports SET preview=NULL, source_digest=NULL
                WHERE owner_actor_id=:owner AND preview_id=:preview
            """),
                params,
            )
            return None
        if data is not None:
            count = await self.session.scalar(
                text("""
                SELECT count(*) FROM workbench_skill_imports
                WHERE owner_actor_id=:owner AND preview IS NOT NULL AND expires_at>now()
            """),
                params,
            )
            if count is not None and count >= 10:
                raise StaleStateVersion(
                    "Close unused previews before importing another Skill"
                )
        await self.session.execute(
            text("""
            INSERT INTO workbench_skill_imports (owner_actor_id,preview_id,source_digest,preview)
            VALUES (:owner,:preview,:source,CAST(:data AS jsonb))
        """),
            {
                **params,
                "source": source_digest,
                "data": json.dumps(data, ensure_ascii=False)
                if data is not None
                else None,
            },
        )
        return await self.skill_import(owner, preview_id)

    async def skill_import_receipt(self, owner, operation_id):
        result = await self.session.execute(
            text("""
            SELECT i.preview_id,i.operation_id,i.confirmation_digest,i.asset_id,i.installed_at,
                   s.operation,s.revision,s.classification_revision,s.affiliations,s.paths
            FROM workbench_skill_imports i
            LEFT JOIN workbench_resource_specialties s
              ON s.owner_actor_id=i.owner_actor_id AND s.operation=i.operation_id
             AND s.request_hash=i.confirmation_digest AND s.kind='skill' AND s.asset_id=i.asset_id
            WHERE i.owner_actor_id=:owner AND i.operation_id=:operation
        """),
            {"owner": owner, "operation": operation_id},
        )
        return result.mappings().one_or_none()

    async def finish_skill_import(
        self, owner, preview_id, operation_id, confirmation, asset_id
    ):
        result = await self.session.scalar(
            text("""
            UPDATE workbench_skill_imports
            SET preview=NULL,operation_id=:operation,confirmation_digest=:confirmation,
                asset_id=:asset,installed_at=clock_timestamp()
            WHERE owner_actor_id=:owner AND preview_id=:preview
                AND preview IS NOT NULL AND expires_at>clock_timestamp() RETURNING asset_id
        """),
            {
                "owner": owner,
                "preview": preview_id,
                "operation": operation_id,
                "confirmation": confirmation,
                "asset": asset_id,
            },
        )
        if result is None:
            raise StaleStateVersion("Skill preview expired")

    async def cleanup_skill_imports(self):
        return await self.session.scalar(
            text("""
            WITH expired AS (
                DELETE FROM workbench_skill_imports
                WHERE operation_id IS NULL AND expires_at<=clock_timestamp() RETURNING 1
            ) SELECT count(*) FROM expired
        """)
        )
