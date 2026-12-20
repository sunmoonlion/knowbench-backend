"""Serialize owner decisions with the source checks used by both dispatchers."""

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.states import TASK_TERMINAL

# Report counts only. Bind the preview to the exact versions and affected
# records, including private references that cannot be disclosed.
_IMPACT = """
, pinned AS (
    SELECT t.*,jsonb_build_object('source',source_id::text,'version',version::text,
        'kind','registered_script','digest',digest) AS registered,
        jsonb_build_object('source_id',source_id::text,'version',version,
        'kind','script','digest',digest) AS direct
    FROM targets t
), calls AS (
    SELECT DISTINCT c.id,c.owner_actor_id=p.owner_actor_id AS personal,c.status,
      c.status NOT IN ('succeeded','failed','not_dispatched','expired','declined','cancelled')
        OR c.detail->>'script_cleanup_pending'='true' AS running,
      c.status='unknown' OR f.state NOT IN ('released','spent') OR f.issue IS NOT NULL
        OR (o.ref IS NOT NULL AND (o.ack IS NULL OR o.issue IS NOT NULL)) AS pending
    FROM workbench_calls c
    LEFT JOIN workbench_script_funding f ON f.reference=c.id
    LEFT JOIN workbench_usage_outbox o ON o.ref=c.id
    CROSS JOIN pinned p
    WHERE c.kind='tool' AND (
      c.owner_actor_id=p.owner_actor_id AND c.detail->'source' @> p.direct OR
      c.detail->>'registered_source_owner'=CAST(p.owner_actor_id AS text)
          AND c.detail->'registered_source' @> p.registered
    )
), affected AS (
    SELECT 'versions' AS category, concat(owner_actor_id,':',source_id,':',version) AS id,
        concat(control_revision,':',digest) AS rev FROM targets
    UNION ALL
    SELECT 'frozen',m.method_id::text,m.version::text
    FROM workbench_formal_methods m CROSS JOIN pinned p
    WHERE m.owner_actor_id=p.owner_actor_id AND m.document#>'{draft,source}' @> p.registered
    UNION ALL
    SELECT DISTINCT 'tasks',t.id::text,t.state FROM workbench_tasks t CROSS JOIN pinned p
    WHERE t.owner_actor_id=p.owner_actor_id AND NOT t.state=ANY(CAST(:terminal AS text[])) AND (
        t.pack_snapshot->'source' @> p.direct OR
        t.pack_snapshot#>'{draft,source}' @> p.registered OR
        t.pack_snapshot->'dependencies' @> jsonb_build_array(
          jsonb_build_object('draft',jsonb_build_object('source',p.registered)))
    )
    UNION ALL
    SELECT 'requests',r.id::text,r.revision::text
    FROM workbench_program_environment_requests r CROSS JOIN pinned p
    WHERE r.owner_actor_id=p.owner_actor_id AND r.source_id=p.source_id
      AND r.source_version=p.version AND r.source_digest=p.digest
      AND r.state IN ('pending','reviewing','preparing','verification','ready')
    UNION ALL SELECT 'calls',id::text,status FROM calls WHERE personal AND running
    UNION ALL SELECT 'unsettled',id::text,status FROM calls WHERE personal AND pending
    UNION ALL SELECT 'unverified',id::text,status FROM calls WHERE NOT personal AND (running OR pending)
)
SELECT category,count(*) AS n,
    encode(sha256(convert_to(jsonb_agg(jsonb_build_array(id,rev) ORDER BY id,rev)::text,'UTF8')),'hex') AS signature
FROM affected GROUP BY category ORDER BY category
"""

_RECEIPT = """
    SELECT c.operation_id,c.source_id,c.version,c.digest,c.revision,c.action,c.changed_at,
           c.command_digest,c.remains_disabled,n.seen_at IS NULL AS unread
    FROM workbench_program_changes c JOIN workbench_program_notices n USING (owner_actor_id,operation_id)
    WHERE c.owner_actor_id=:owner
"""


async def affected_records(session, targets, values):
    query = text("WITH targets AS (" + targets + ")" + _IMPACT)
    rows = (
        await session.execute(query, dict(values, terminal=sorted(TASK_TERMINAL)))
    ).mappings()
    return {row.category: (row.n, row.signature) for row in rows}


class ProgramControls:
    session: AsyncSession

    async def program_control(self, owner, target, *, lock=False):
        row = (
            (
                await self.session.execute(
                    text(
                        """
            SELECT s.control_revision,s.withdrawn_at,s.disabled_at,s.suspended_at,
                   s.owner_disabled_at,s.environment_suspended_at,s.program_contract,s.name,
                   s.digest='sha256:' || encode(sha256(convert_to(s.content,'UTF8')),'hex') AS verified
            FROM workbench_registry_sources s
            WHERE s.owner_actor_id=:owner AND s.source_id=:source_id AND s.kind='script'
              AND s.version=:version AND s.digest=:digest
        """
                        + (" FOR UPDATE OF s" if lock else " FOR SHARE OF s")
                    ),
                    dict(
                        owner=owner,
                        source_id=target.source_id,
                        version=target.version,
                        digest=target.digest,
                    ),
                )
            )
            .mappings()
            .one_or_none()
        )
        if not row:
            raise NotFound("Program version not found")
        return row

    async def program_impact(self, owner, target):
        return await affected_records(
            self.session,
            """
            SELECT owner_actor_id,source_id,version,digest,control_revision
            FROM workbench_registry_sources
            WHERE owner_actor_id=:owner AND source_id=:source_id AND version=:version AND digest=:digest
        """,
            dict(owner=owner, **target.model_dump()),
        )

    async def program_receipt(self, owner, operation, *, lock=False):
        if lock:
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,140))"),
                dict(key=f"program-change:{owner}:{operation}"),
            )
        return (
            (
                await self.session.execute(
                    text(_RECEIPT + " AND c.operation_id=:op"),
                    dict(owner=owner, op=operation),
                )
            )
            .mappings()
            .one_or_none()
        )

    async def latest_program_receipt(self, owner, target, revision):
        return (
            (
                await self.session.execute(
                    text(
                        _RECEIPT
                        + """
            AND c.source_id=:source AND c.version=:version AND c.revision=:revision
        """
                    ),
                    dict(
                        owner=owner,
                        source=target.source_id,
                        version=target.version,
                        revision=revision,
                    ),
                )
            )
            .mappings()
            .one()
        )

    async def change_program(self, owner, command, proof, impact, fingerprint):
        updated = (
            await self.session.execute(
                text("""
            WITH stamp AS (SELECT clock_timestamp() AS at), changed AS (
              UPDATE workbench_registry_sources s
              SET control_revision=s.control_revision+1,control_changed_at=stamp.at,
                  owner_disabled_at=CASE WHEN :action='disable' THEN stamp.at
                    WHEN :action IN ('suspend','reopen') THEN s.owner_disabled_at END,
                  suspended_at=CASE WHEN :action='suspend' THEN stamp.at
                    WHEN :action<>'reopen' THEN s.suspended_at END,
                  withdrawn_at=CASE WHEN :action='withdraw' THEN stamp.at END
              FROM stamp
              WHERE s.owner_actor_id=:owner AND s.source_id=:source_id AND s.version=:version
                AND s.kind='script' AND s.digest=:digest AND s.control_revision=:revision
                AND s.withdrawn_at IS NULL
              RETURNING s.owner_actor_id,s.source_id,s.version,s.digest,s.control_revision,s.control_changed_at,s.disabled_at
            ), recorded AS (
              INSERT INTO workbench_program_changes(
                owner_actor_id,operation_id,source_id,version,digest,command_digest,revision,
                action,impact,impact_digest,environment_fingerprint,changed_at,remains_disabled)
              SELECT owner_actor_id,:operation_id,source_id,version,digest,:proof,control_revision,
                :action,CAST(:impact AS jsonb),:impact_digest,:fingerprint,control_changed_at,
                :action='reopen' AND disabled_at IS NOT NULL
              FROM changed RETURNING owner_actor_id,operation_id
            )
            INSERT INTO workbench_program_notices(owner_actor_id,operation_id)
            SELECT owner_actor_id,operation_id FROM recorded RETURNING operation_id
        """),
                dict(
                    owner=owner,
                    **command.model_dump(),
                    proof=proof,
                    impact=json.dumps(impact.model_dump()),
                    fingerprint=fingerprint,
                ),
            )
        ).scalar_one_or_none()
        if updated is None:
            raise StaleStateVersion("Program status changed")

    async def acknowledge_program(self, owner, receipt):
        # Acknowledging an older notice cannot dismiss a newer decision.
        await self.session.execute(
            text("""
            UPDATE workbench_program_notices n SET seen_at=clock_timestamp()
            FROM workbench_program_changes c
            WHERE n.owner_actor_id=:owner AND n.seen_at IS NULL AND n.owner_actor_id=c.owner_actor_id
              AND n.operation_id=c.operation_id AND c.source_id=:source AND c.version=:version
              AND c.revision<=:revision
        """),
            dict(
                owner=owner,
                source=receipt.source_id,
                version=receipt.version,
                revision=receipt.revision,
            ),
        )

    async def program_epoch(self, owner, source, *, task_id=None):
        row = (
            (
                await self.session.execute(
                    text("""
            SELECT s.control_revision,
                s.control_changed_at IS NULL OR CAST(:task AS uuid) IS NULL OR EXISTS (
                    SELECT FROM workbench_tasks t LEFT JOIN workbench_test_runs r
                      ON r.run_id::text=t.pack_snapshot->>'run_id'
                    WHERE t.id=:task AND t.created_at>s.control_changed_at
                      AND (t.pack_source<>'formal-test' OR r.created_at>s.control_changed_at)
                ) AS current
            FROM workbench_registry_sources s
            WHERE s.owner_actor_id=:owner AND s.source_id=:source AND s.version=:version
              AND s.digest=:digest AND s.kind='script' AND s.withdrawn_at IS NULL AND s.disabled_at IS NULL
            FOR SHARE OF s
        """),
                    dict(
                        owner=owner,
                        source=source.source_id,
                        version=source.version,
                        digest=source.digest,
                        task=task_id,
                    ),
                )
            )
            .mappings()
            .one_or_none()
        )
        if not row or not row.current:
            raise StaleStateVersion("Review the current program before dispatch")
        return row.control_revision
