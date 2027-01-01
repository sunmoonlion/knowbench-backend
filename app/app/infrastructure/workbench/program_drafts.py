"""Private program editing. Discard and registration remove the working copy."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.program_drafts import DraftHead, DraftPage, ProgramDraft
from app.domain.workbench.registry_sources import RegisteredSource


class ProgramDrafts:
    session: AsyncSession

    async def recent_drafts(self, owner, before, after):
        rows = (
            (
                await self.session.execute(
                    text("""
            SELECT draft_id,revision,updated_at,fields->>'name' AS name,origin_version
            FROM workbench_program_drafts
            WHERE owner_actor_id=:owner AND operation_id IS NULL AND workdraft_id IS NULL
              AND (CAST(:before AS timestamptz) IS NULL OR (updated_at,draft_id)<(:before,:after))
            ORDER BY updated_at DESC,draft_id DESC LIMIT 11
        """),
                    dict(owner=owner, before=before, after=after),
                )
            )
            .mappings()
            .all()
        )
        return DraftPage.model_validate(dict(items=rows[:10], more=len(rows) > 10))

    async def lock_draft(self, owner, draft, operation=None):
        # Serialize first writes too. A missing row cannot be locked with FOR UPDATE.
        for key in ([f"decision:{operation}"] if operation else []) + [
            f"draft:{draft}"
        ]:
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,145))"),
                dict(key=f"{owner}:{key}"),
            )
        if operation and await self.session.scalar(
            text("""
            SELECT 1 FROM workbench_program_drafts
            WHERE owner_actor_id=:owner AND operation_id=:operation AND draft_id<>:draft
        """),
            dict(owner=owner, operation=operation, draft=draft),
        ):
            raise IdempotencyConflict("Operation belongs to another draft")

    async def draft_scope(self, owner, draft):
        row = (
            await self.session.execute(
                text("""
            SELECT workdraft_id FROM workbench_program_drafts
            WHERE owner_actor_id=:owner AND draft_id=:draft
        """),
                dict(owner=owner, draft=draft),
            )
        ).one_or_none()
        if row is None:
            raise NotFound("Program draft not found")
        return row.workdraft_id

    async def adoption_matches(self, owner, draft, workdraft, basis):
        return await self.session.scalar(
            text("""
            SELECT adoption_basis=:basis FROM workbench_program_drafts
            WHERE owner_actor_id=:owner AND draft_id=:draft AND workdraft_id=:workdraft
        """),
            dict(owner=owner, draft=draft, workdraft=workdraft, basis=basis),
        )

    async def program_draft(self, owner, draft, *, workdraft=None):
        row = (
            (
                await self.session.execute(
                    text("""
            SELECT d.*,h.version AS head_version,h.digest AS head_digest,
                h.removed AS head_removed,c.digest AS compared_digest,
                s.name,s.digest,s.kind,s.program_contract,
                (SELECT jsonb_object_agg(t.entry, jsonb_build_object(
                   'operation',t.operation,'revision',t.revision,
                   'classification_revision',t.classification_revision,
                   'affiliations',t.affiliations,'paths',t.paths))
                 FROM workbench_resource_specialties t
                 WHERE t.owner_actor_id=d.owner_actor_id AND t.kind='program'
                   AND t.asset_id=d.saved_id AND t.asset_revision=d.saved_version
                   AND t.revision=1 AND t.request_hash=d.stamp) classifications
            FROM workbench_program_drafts d
            LEFT JOIN workbench_registry_sources s ON s.owner_actor_id=d.owner_actor_id
              AND s.source_id=d.saved_id AND s.version=d.saved_version
            LEFT JOIN workbench_registry_sources c ON c.owner_actor_id=d.owner_actor_id
              AND c.source_id=d.origin_id AND c.version=d.compared_version
            LEFT JOIN LATERAL (
                SELECT version,digest,deletion_id IS NOT NULL AS removed FROM workbench_registry_sources
                WHERE owner_actor_id=d.owner_actor_id AND source_id=d.origin_id
                  AND d.operation_id IS NULL ORDER BY version DESC LIMIT 1
            ) h ON true
            WHERE d.owner_actor_id=:owner AND d.draft_id=:draft
              AND d.workdraft_id IS NOT DISTINCT FROM :workdraft
        """),
                    dict(owner=owner, draft=draft, workdraft=workdraft),
                )
            )
            .mappings()
            .one_or_none()
        )
        if not row:
            return None
        return ProgramDraft(
            draft_id=draft,
            revision=row.revision,
            stamp=row.stamp,
            updated_at=row.updated_at,
            origin=ProgramTarget(
                source_id=row.origin_id,
                version=row.origin_version,
                digest=row.origin_digest,
            )
            if row.origin_id
            else None,
            latest=DraftHead(
                source_id=row.origin_id,
                version=row.head_version,
                digest=row.head_digest,
                removed=row.head_removed,
            )
            if row.head_version
            else None,
            compared=DraftHead(
                source_id=row.origin_id,
                version=row.compared_version,
                digest=row.compared_digest,
                removed=row.compared_removed,
            )
            if row.compared_version
            else None,
            fields=row.fields,
            classifications=row.classifications or {},
            operation_id=row.operation_id,
            saved=RegisteredSource(
                source_id=row.saved_id,
                version=row.saved_version,
                kind=row.kind,
                name=row.name,
                digest=row.digest,
                program_contract=row.program_contract,
            )
            if row.saved_id
            else None,
        )

    async def check_draft_origin(self, owner, origin, reviewed):
        # A removed revision still occupies its number. Never read its content.
        ok = await self.session.scalar(
            text("""
            SELECT s.kind='script' AND s.digest=:digest
              AND s.deletion_id IS NULL
              AND s.digest='sha256:' || encode(sha256(convert_to(s.content,'UTF8')),'hex')
              AND (CAST(:head AS integer) IS NULL OR
                  (h.version=:head AND h.digest=:head_digest
                    AND (h.deletion_id IS NOT NULL)=:removed))
            FROM workbench_registry_sources s
            JOIN workbench_registry_sources h USING(owner_actor_id,source_id)
            WHERE s.owner_actor_id=:owner AND s.source_id=:source_id AND s.version=:version
            ORDER BY h.version DESC LIMIT 1 FOR SHARE OF s,h
        """),
            dict(
                owner=owner,
                head=reviewed.version if reviewed else None,
                head_digest=reviewed.digest if reviewed else None,
                removed=reviewed.removed if reviewed else None,
                **origin.model_dump(),
            ),
        )
        if not ok:
            raise StaleStateVersion("Compare with the current program version")

    async def save_draft(self, owner, draft, edit, stamp, *, workdraft=None):
        if workdraft and edit.revision == 0:
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,151))"),
                dict(key=f"{owner}:workdraft:{workdraft}"),
            )
            if await self.session.scalar(
                text("""
                SELECT 1 FROM workbench_program_drafts
                WHERE owner_actor_id=:owner AND workdraft_id=:workdraft AND operation_id IS NULL
            """),
                dict(owner=owner, workdraft=workdraft),
            ):
                raise StaleStateVersion("Review the current workshop candidate")
        origin = edit.origin
        changed = await self.session.scalar(
            text("""
            INSERT INTO workbench_program_drafts
                (owner_actor_id,draft_id,revision,stamp,origin_id,origin_version,origin_digest,
                 compared_version,compared_removed,fields,workdraft_id)
            VALUES (:owner,:draft,:revision,:stamp,:source,:version,:digest,
                    :compared,:removed,CAST(:fields AS jsonb),:workdraft)
            ON CONFLICT (owner_actor_id,draft_id) DO UPDATE SET
                revision=excluded.revision,stamp=excluded.stamp,updated_at=clock_timestamp(),
                compared_version=excluded.compared_version,compared_removed=excluded.compared_removed,
                fields=excluded.fields
            WHERE workbench_program_drafts.operation_id IS NULL
              AND workbench_program_drafts.workdraft_id IS NOT DISTINCT FROM excluded.workdraft_id
              AND workbench_program_drafts.revision=excluded.revision-1
              AND (workbench_program_drafts.origin_id,workbench_program_drafts.origin_version,
                   workbench_program_drafts.origin_digest) IS NOT DISTINCT FROM
                  (excluded.origin_id,excluded.origin_version,excluded.origin_digest)
            RETURNING revision
        """),
            dict(
                owner=owner,
                draft=draft,
                workdraft=workdraft,
                revision=edit.revision + 1,
                stamp=stamp,
                source=origin.source_id if origin else None,
                version=origin.version if origin else None,
                digest=origin.digest if origin else None,
                compared=edit.compared.version if edit.compared else None,
                removed=edit.compared.removed if edit.compared else None,
                fields=edit.fields.model_dump_json(),
            ),
        )
        if not changed:
            raise StaleStateVersion("Compare the other draft revision")

    async def close_draft(
        self, owner, draft, decision, saved, *, workdraft=None, basis=None
    ):
        changed = await self.session.scalar(
            text("""
            UPDATE workbench_program_drafts SET fields=NULL,operation_id=:operation,
                saved_id=:source,saved_version=:version,adoption_basis=:basis,updated_at=clock_timestamp()
            WHERE owner_actor_id=:owner AND draft_id=:draft AND revision=:revision
              AND stamp=:stamp AND operation_id IS NULL
              AND workdraft_id IS NOT DISTINCT FROM :workdraft
            RETURNING draft_id
        """),
            dict(
                owner=owner,
                draft=draft,
                operation=decision.operation_id,
                workdraft=workdraft,
                basis=basis,
                source=saved["source_id"] if saved else None,
                version=saved["version"] if saved else None,
                revision=decision.revision,
                stamp=decision.stamp,
            ),
        )
        if not changed:
            raise StaleStateVersion("Review the draft before confirming")
