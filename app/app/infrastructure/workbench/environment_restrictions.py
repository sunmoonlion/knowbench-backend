"""Fence one cloud fingerprint. Never select a target by name or package similarity."""

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.programs import EnvironmentBinding, EnvironmentEvidence
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.script_contract_generated import program_baseline
from app.infrastructure.workbench.program_controls import affected_records
from app.infrastructure.workbench.program_selections import ACCEPTED_EVIDENCE

_SCOPE = """
    s.kind='script' AND s.withdrawn_at IS NULL AND (
        (:fingerprint=:baseline AND s.program_contract->'environment'=CAST(:required AS jsonb))
        OR EXISTS (
            SELECT FROM workbench_program_environment_selections x
            WHERE x.owner_actor_id=s.owner_actor_id AND x.source_id=s.source_id
              AND x.version=s.version AND x.fingerprint=:fingerprint
        )
    )
"""
_TARGETS = (
    """
    SELECT s.owner_actor_id,s.source_id,s.version,s.digest,s.control_revision
    FROM workbench_registry_sources s WHERE
"""
    + _SCOPE
)


def _scope(fingerprint):
    baseline = program_baseline()
    return dict(
        fingerprint=fingerprint,
        baseline=baseline.fingerprint(),
        required=baseline.model_dump_json(),
    )


class EnvironmentRestrictions:
    session: AsyncSession

    async def environment_revision(self, fingerprint, *, lock=False, exclusive=False):
        if lock:
            func = (
                "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
            )
            await self.session.execute(
                text(f"SELECT {func}(hashtextextended(:fingerprint,142))"),
                dict(fingerprint=fingerprint),
            )
        return await self.session.scalar(
            text("""
            SELECT coalesce(max(revision),0) FROM workbench_environment_restrictions
            WHERE fingerprint=:fingerprint
        """),
            dict(fingerprint=fingerprint),
        )

    async def environment_impact(self, fingerprint, *, lock):
        values = _scope(fingerprint)
        if lock:
            # Registration and new selections already share the fingerprint
            # fence. Existing controls serialize on the program rows themselves.
            await self.session.execute(
                text(
                    _TARGETS
                    + " ORDER BY s.owner_actor_id,s.source_id,s.version FOR UPDATE OF s"
                ),
                values,
            )
        return await affected_records(self.session, _TARGETS, values)

    async def environment_bindings(self, fingerprint):
        # Fetch the original verification for all selected versions in a single
        # query. A missing verification must still produce a row for the check.
        rows = await self.session.execute(
            text(
                """
            SELECT s.digest AS target_digest,s.program_contract,
                s.digest='sha256:' || encode(sha256(convert_to(s.content,'UTF8')),'hex') AS verified,
                s.environment_suspended_at IS NOT NULL AS held, evidence.*
            FROM workbench_registry_sources s
            LEFT JOIN ("""
                + ACCEPTED_EVIDENCE
                + """ WHERE x.fingerprint=:fingerprint) evidence
              ON evidence.owner_actor_id=s.owner_actor_id AND evidence.source_id=s.source_id
                AND evidence.selected_version=s.version
            WHERE """
                + _SCOPE
            ),
            _scope(fingerprint),
        )
        result = []
        for row in rows.mappings():
            record = dict(row)
            target_digest = record.pop("target_digest")
            contract = record.pop("program_contract")
            verified, held = record.pop("verified"), record.pop("held")
            evidence = EnvironmentEvidence(**record) if record["request_id"] else None
            result.append(
                EnvironmentBinding(target_digest, contract, verified, held, evidence)
            )
        return result

    async def restrict_environment(self, restriction, command, proof, preview):
        values = dict(
            **_scope(preview.fingerprint),
            rid=restriction,
            revision=command.revision + 1,
            action=command.action,
            proof=proof,
            impact=preview.impact.model_dump_json(),
            impact_digest=command.preview,
            version=command.version,
        )
        stamp = (
            await self.session.execute(
                text("""
            INSERT INTO workbench_environment_restrictions(
                id,fingerprint,revision,action,command_digest,impact_digest,impact,reported_version)
            VALUES (:rid,:fingerprint,:revision,:action,:proof,:impact_digest,CAST(:impact AS jsonb),:version)
            RETURNING changed_at
        """),
                values,
            )
        ).scalar_one()
        changed = (
            await self.session.execute(
                text(
                    """
            WITH changed AS (
                UPDATE workbench_registry_sources s
                SET control_revision=s.control_revision+1,control_changed_at=:stamp,
                    environment_suspended_at=CASE WHEN :action='suspend_environment'
                        THEN CAST(:stamp AS timestamptz) END
                WHERE """
                    + _SCOPE
                    + """
                RETURNING owner_actor_id,source_id,version,digest,control_revision,disabled_at
            ), recorded AS (
                INSERT INTO workbench_program_changes(
                    owner_actor_id,operation_id,source_id,version,digest,command_digest,revision,
                    action,impact,impact_digest,environment_fingerprint,changed_at,remains_disabled,restriction_id)
                SELECT owner_actor_id,gen_random_uuid(),source_id,version,digest,:proof,control_revision,
                    :action,CAST(:local AS jsonb),:impact_digest,:fingerprint,:stamp,
                    :action='reopen_environment' AND disabled_at IS NOT NULL,:rid
                FROM changed RETURNING owner_actor_id,operation_id
            ), notified AS (
                INSERT INTO workbench_program_notices(owner_actor_id,operation_id)
                SELECT owner_actor_id,operation_id FROM recorded RETURNING 1
            )
            SELECT count(*) FROM notified
        """
                ),
                dict(
                    values,
                    stamp=stamp,
                    local=json.dumps({"environment": preview.fingerprint}),
                ),
            )
        ).scalar_one()
        if changed != preview.versions:
            raise StaleStateVersion("Review affected program versions")
