"""Only the last recommendation applies, even when its target is unavailable."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

VALID_CONTENT = (
    "s.digest='sha256:' || encode(sha256(convert_to(s.content,'UTF8')), 'hex')"
)
LATEST_CHOICE = """
    LEFT JOIN LATERAL (
        SELECT r.version AS chosen, r.digest AS chosen_digest,
               r.recommend, r.generation, r.decided_at
        FROM workbench_program_recommendations r
        WHERE r.owner_actor_id=s.owner_actor_id AND r.source_id=s.source_id
        ORDER BY r.generation DESC LIMIT 1
    ) choice ON true
"""
RECOMMENDED = f"""
    CASE WHEN choice.recommend AND s.version=choice.chosen
          AND s.digest=choice.chosen_digest AND s.program_contract IS NOT NULL
          AND s.withdrawn_at IS NULL AND s.disabled_at IS NULL AND s.deletion_id IS NULL
         THEN {VALID_CONTENT} ELSE false END
"""
_RECEIPT = "operation_id,source_id,version,digest,recommend,basis,generation,decided_at"


class ProgramRecommendations:
    session: AsyncSession

    async def recommendation_receipt(self, owner, operation, *, lock=False):
        if lock:
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 71))"),
                {"key": f"recommendation:{owner}:{operation}"},
            )
        row = (
            (
                await self.session.execute(
                    text(f"""SELECT {_RECEIPT} FROM workbench_program_recommendations
                WHERE owner_actor_id=:owner AND operation_id=:operation"""),
                    {"owner": owner, "operation": operation},
                )
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row else None

    async def recommendation_head(self, owner, target):
        row = (
            (
                await self.session.execute(
                    text(f"""
            SELECT s.version AS head, coalesce(choice.generation,0) AS generation,
                   coalesce(choice.recommend AND choice.chosen=:version
                            AND choice.chosen_digest=:digest, false) AS recommended
            FROM workbench_registry_sources s {LATEST_CHOICE}
            WHERE s.owner_actor_id=:owner AND s.source_id=:source_id AND s.kind='script'
            ORDER BY s.version DESC LIMIT 1
        """),
                    {"owner": owner, **target.model_dump()},
                )
            )
            .mappings()
            .one()
        )
        return dict(row)

    async def append_recommendation(self, owner, command, generation):
        row = (
            (
                await self.session.execute(
                    text(f"""
            INSERT INTO workbench_program_recommendations
              (owner_actor_id,operation_id,source_id,version,digest,recommend,basis,generation)
            VALUES (:owner,:operation_id,:source_id,:version,:digest,:recommend,:basis,:generation)
            RETURNING {_RECEIPT}
        """),
                    {"owner": owner, "generation": generation, **command.model_dump()},
                )
            )
            .mappings()
            .one()
        )
        return dict(row)
