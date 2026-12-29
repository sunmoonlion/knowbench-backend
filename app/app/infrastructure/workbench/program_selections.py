"""Read accepted evidence or copy an owned source in PostgreSQL, never via the client."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.programs import EnvironmentEvidence
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion

ACCEPTED_EVIDENCE = """
    SELECT r.owner_actor_id, r.source_id, r.id AS request_id, r.revision, r.state, r.environment,
           d.revision AS verified_revision, c.image, p.base_revision,
           p.requirements, p.requirements_digest, x.version AS selected_version, x.fingerprint,
           s.version AS original_version, s.digest AS original_digest
    FROM workbench_program_environment_requests r
    JOIN workbench_registry_sources s ON s.owner_actor_id=r.owner_actor_id
        AND s.source_id=r.source_id AND s.version=r.source_version
        AND s.digest=r.source_digest AND s.kind='script'
        AND s.program_contract->'environment'=r.environment
    JOIN workbench_environment_decisions d ON d.request_id=r.id
        AND d.action='verify' AND d.preparation_id=r.preparation_id
    JOIN workbench_environment_checks c ON c.preparation_id=r.preparation_id
        AND c.id=d.check_id AND c.state='passed'
    JOIN workbench_environment_preparations p ON p.id=c.preparation_id AND p.scope='cloud'
    LEFT JOIN workbench_program_environment_selections x ON x.request_id=r.id
        AND x.request_revision=d.revision AND x.owner_actor_id=r.owner_actor_id
        AND x.source_id=r.source_id
"""


class ProgramSelections:
    session: AsyncSession

    async def accepted_environment(
        self, owner, source_id, version, *, selected=False, lock=False
    ) -> EnvironmentEvidence | None:
        clause = "x.version=:version" if selected else "r.source_version=:version"
        if lock and not selected:
            clause += " AND s.disabled_at IS NULL AND s.withdrawn_at IS NULL"
        sql = (
            ACCEPTED_EVIDENCE
            + " WHERE r.owner_actor_id=:owner AND r.source_id=:source AND "
            + clause
        )
        if lock:
            sql += " FOR SHARE OF r, s"
        row = (
            (
                await self.session.execute(
                    text(sql), dict(owner=owner, source=source_id, version=version)
                )
            )
            .mappings()
            .one_or_none()
        )

        return EnvironmentEvidence(**row) if row else None

    async def compare_program_versions(self, owner, source_id, version):
        row = (
            (
                await self.session.execute(
                    text("""
            SELECT latest.version,latest.digest,
                array_remove(ARRAY[
                    CASE WHEN orig.name<>latest.name THEN 'name' END,
                    CASE WHEN orig.digest<>latest.digest THEN 'content' END
                ],NULL) || ARRAY(
                    SELECT k FROM jsonb_object_keys(orig.program_contract) k
                    WHERE orig.program_contract->k IS DISTINCT FROM latest.program_contract->k ORDER BY k
                ) AS changed
            FROM workbench_registry_sources orig
            JOIN workbench_registry_sources latest ON latest.owner_actor_id=orig.owner_actor_id
                AND latest.source_id=orig.source_id
            WHERE orig.owner_actor_id=:owner AND orig.source_id=:source AND orig.version=:version
              AND orig.kind='script'
            ORDER BY latest.version DESC LIMIT 1
        """),
                    dict(owner=owner, source=source_id, version=version),
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise NotFound("Program revision is unavailable")
        return dict(row)

    async def selection_receipt(self, owner, operation, proof):
        # A withdrawn version is still the result of this exact operation.
        # Dispatch checks current eligibility separately from this receipt.
        row = (
            (
                await self.session.execute(
                    text("""
            SELECT x.command_digest,s.source_id,s.version,s.kind,s.name,s.digest,s.program_contract
            FROM workbench_program_environment_selections x
            JOIN workbench_registry_sources s ON s.owner_actor_id=x.owner_actor_id
                AND s.source_id=x.source_id AND s.version=x.version
            WHERE x.owner_actor_id=:owner AND x.operation_id=:operation
        """),
                    dict(owner=owner, operation=operation),
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        value = dict(row)
        if value.pop("command_digest") != proof:
            raise IdempotencyConflict("Selection operation belongs to another revision")
        return value

    async def lock_selection(self, owner, operation):
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,139))"),
            dict(key=f"environment-selection:{owner}:{operation}"),
        )

    async def index_program(self, owner, row):
        from app.infrastructure.workbench.catalog_entries import terms

        await self.session.execute(
            text("""INSERT INTO workbench_program_search(owner_actor_id,source_id,version,terms)
            VALUES(:o,:id,:v,:terms)
            ON CONFLICT (owner_actor_id,source_id) DO UPDATE SET version=excluded.version,terms=excluded.terms
            WHERE workbench_program_search.version<excluded.version"""),
            dict(
                o=owner,
                id=row["source_id"],
                v=row["version"],
                terms=terms(row["name"], row["program_contract"]["purpose"]),
            ),
        )

    async def save_selection(self, owner, cmd, proof, access):
        values = dict(
            owner=owner,
            source=cmd.source_id,
            version=cmd.version,
            digest=cmd.digest,
            request=cmd.request_id,
            rev=cmd.request_revision,
            next=cmd.latest_version + 1,
            fingerprint=cmd.fingerprint,
            operation=cmd.operation_id,
            proof=proof,
            access=access,
        )
        row = (
            (
                await self.session.execute(
                    text("""
            WITH created AS (
                INSERT INTO workbench_registry_sources(
                    owner_actor_id,source_id,version,kind,name,content,digest,program_contract
                )
                SELECT owner_actor_id,source_id,:next,kind,name,content,digest,program_contract
                FROM workbench_registry_sources
                WHERE owner_actor_id=:owner AND source_id=:source AND version=:version
                  AND digest=:digest AND withdrawn_at IS NULL AND disabled_at IS NULL AND kind='script'
                  AND digest='sha256:' || encode(sha256(convert_to(content,'UTF8')), 'hex')
                RETURNING owner_actor_id,source_id,version,kind,name,digest,program_contract
            ), pinned AS (
                INSERT INTO workbench_program_environment_selections(
                    owner_actor_id,source_id,version,operation_id,command_digest,
                    request_id,request_revision,fingerprint,access_digest
                )
                SELECT owner_actor_id,source_id,version,:operation,:proof,:request,:rev,:fingerprint,:access
                FROM created RETURNING version
            )
            SELECT source_id,version,kind,name,digest,program_contract FROM created JOIN pinned USING(version)
        """),
                    values,
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise StaleStateVersion("Program changed before selection")
        await self.index_program(owner, row)
        return dict(row)
