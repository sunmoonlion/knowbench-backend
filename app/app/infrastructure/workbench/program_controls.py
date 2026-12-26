"""Serialize owner decisions with the source checks used by both dispatchers."""

import json
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.program_controls import ProgramControlRecord, ProgramTarget
from app.domain.workbench.states import TASK_TERMINAL
from app.infrastructure.workbench.script_holds import SCRIPT_METERS

PROGRAM_STATE = """
    CASE WHEN s.erased_at IS NOT NULL THEN 'deleted'
         WHEN s.deletion_id IS NOT NULL THEN 'deleting'
         WHEN s.withdrawn_at IS NOT NULL THEN 'withdrawn'
         WHEN s.disabled_at IS NOT NULL THEN 'disabled' ELSE 'active' END
"""

# Report counts only. Bind the preview to the exact versions and affected
# records, including private references that cannot be disclosed.
_TARGET = """
    SELECT owner_actor_id,source_id,version,digest,control_revision
    FROM workbench_registry_sources
    WHERE owner_actor_id=:owner AND source_id=:source_id AND version=:version AND digest=:digest
"""

_CALLS = """
, pinned AS (
    SELECT t.*,jsonb_build_object('source',source_id::text,'version',version::text,
        'kind','registered_script','digest',digest) AS registered,
        jsonb_build_object('source_id',source_id::text,'version',version,
        'kind','script','digest',digest) AS direct
    FROM targets t
), calls AS (
    SELECT DISTINCT c.id,c.task_id,c.attempt_id,c.owner_actor_id=p.owner_actor_id AS personal,c.status,
      c.status NOT IN ('succeeded','failed','not_dispatched','expired','declined','cancelled')
        OR c.detail->>'script_cleanup_pending'='true' AS running,
      c.status='unknown' OR f.state NOT IN ('released','spent') OR f.issue IS NOT NULL
        OR (o.ref IS NOT NULL AND (o.issue IS NOT NULL OR o.owner<>c.owner_actor_id
            OR o.ack->>'reference' IS DISTINCT FROM c.id::text
            OR o.ack->>'nature' IS DISTINCT FROM 'runtime_estimate'))
        OR EXISTS (
            SELECT FROM workbench_budget_ledger h
            WHERE h.script_call_id=c.id AND h.entry='reserve' AND NOT EXISTS (
                SELECT FROM workbench_budget_ledger d
                LEFT JOIN workbench_budget_ledger l ON l.script_call_id=d.script_call_id AND l.entry='release'
                WHERE d.script_call_id=c.id AND d.entry='consume'
                  AND h.task_id=c.task_id AND h.attempt_id=c.attempt_id
                  AND d.task_id=c.task_id AND d.attempt_id=c.attempt_id
                  AND h.amount=d.amount+coalesce(l.amount,0)
                  AND (l.id IS NULL OR (l.task_id=c.task_id AND l.attempt_id=c.attempt_id
                       AND l.script_evidence=d.script_evidence))
            )
        ) AS pending
    FROM workbench_calls c
    LEFT JOIN workbench_script_funding f ON f.reference=c.id
    LEFT JOIN workbench_usage_outbox o ON o.ref=c.id
    CROSS JOIN pinned p
    WHERE c.kind='tool' AND (
      c.owner_actor_id=p.owner_actor_id AND c.detail->'source' @> p.direct OR
      c.detail->>'registered_source_owner'=CAST(p.owner_actor_id AS text)
          AND c.detail->'registered_source' @> p.registered
    )
)
"""

_IMPACT = (
    _CALLS
    + """
, open_issues AS (
    SELECT DISTINCT i.id,i.revision,c.personal
    FROM runtime_issue i JOIN calls c ON c.task_id=i.task_id
    WHERE i.closed_at IS NULL AND (i.attempt_id=c.attempt_id
       OR i.facts#>>'{program_scope,attempt}'=c.attempt_id::text
       OR i.facts#>>'{execution,program,call_id}'=c.id::text)
), affected AS (
    SELECT 'versions' AS category, concat(owner_actor_id,':',source_id,':',version) AS id,
        concat(control_revision,':',digest) AS rev FROM targets
    UNION ALL
    SELECT DISTINCT 'skill_editions',a.id::text,concat(a.revision,':',i.revision)
    FROM workbench_skill_installations i
    JOIN workbench_skill_versions v ON v.installation_id=i.id
    JOIN workbench_capability_assets a ON a.id=v.asset_id
    JOIN workbench_capability_assets root ON root.id=i.id
    JOIN pinned p ON a.owner_actor_id=p.owner_actor_id AND root.owner_actor_id=p.owner_actor_id
    WHERE a.status<>'disconnected' AND root.status<>'disconnected'
      AND a.detail->'program_requirements' @> jsonb_build_array(p.direct - 'kind')
    UNION ALL
    SELECT 'drafts',d.draft_id::text,d.revision::text
    FROM workbench_program_drafts d JOIN pinned p ON d.owner_actor_id=p.owner_actor_id
      AND d.origin_id=p.source_id AND d.origin_version=p.version AND d.origin_digest=p.digest
    WHERE d.operation_id IS NULL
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
    SELECT DISTINCT 'trials',r.run_id::text,r.status::text
    FROM workbench_test_runs r JOIN auth_user u ON u.subject=r.owner_subject
    JOIN pinned p ON p.owner_actor_id=u.id
    WHERE r.caller='knowlab' AND r.status IN ('accepted','running','waiting')
      AND r.request#>'{draft,source}' @> p.registered
    UNION ALL
    SELECT 'retention',id::text,revision::text FROM open_issues WHERE personal
    UNION ALL SELECT 'unverified',id::text,revision::text FROM open_issues WHERE NOT personal
    UNION ALL
    SELECT 'requests',r.id::text,r.revision::text
    FROM workbench_program_environment_requests r CROSS JOIN pinned p
    WHERE r.owner_actor_id=p.owner_actor_id AND r.source_id=p.source_id
      AND r.source_version=p.version AND r.source_digest=p.digest
      AND r.state IN ('pending','reviewing','preparing','verification')
    UNION ALL SELECT 'calls',id::text,status FROM calls WHERE personal AND running
    UNION ALL SELECT 'unsettled',id::text,status FROM calls WHERE personal AND pending
    UNION ALL SELECT 'unverified',id::text,status FROM calls WHERE NOT personal AND (running OR pending)
)
SELECT category,count(*) AS n,
    encode(sha256(convert_to(jsonb_agg(jsonb_build_array(id,rev) ORDER BY id,rev)::text,'UTF8')),'hex') AS signature
FROM affected GROUP BY category ORDER BY category
"""
)

_RECEIPT = """
    SELECT c.operation_id,c.source_id,c.version,c.digest,c.revision,c.action,c.changed_at,
           c.command_digest,c.remains_disabled,n.seen_at IS NULL AS unread,s.erased_at,
           CASE WHEN c.restriction_id IS NULL THEN c.impact END AS impact
    FROM workbench_program_changes c JOIN workbench_program_notices n USING (owner_actor_id,operation_id)
    LEFT JOIN workbench_registry_sources s ON s.owner_actor_id=c.owner_actor_id AND s.deletion_id=c.operation_id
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

    async def lock_program_environment_request(self, owner, target):
        # Same order as the review desk. Wait for its decision before
        # recomputing the impact of withdrawal under the source lock.
        await self.session.execute(
            text("""
            SELECT id FROM workbench_program_environment_requests
            WHERE owner_actor_id=:owner AND source_id=:source_id
              AND source_version=:version AND source_digest=:digest FOR UPDATE
            """),
            dict(owner=owner, **target.model_dump()),
        )

    async def program_control(
        self, owner: str | UUID, target: ProgramTarget, *, lock: bool = False
    ) -> ProgramControlRecord:
        row = (
            (
                await self.session.execute(
                    text(
                        """
            SELECT s.control_revision,s.withdrawn_at,s.disabled_at,s.suspended_at,
                   s.deletion_id,"""
                        + PROGRAM_STATE
                        + """ AS state,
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
        return ProgramControlRecord.model_validate(row)

    async def program_impact(self, owner, target):
        return await affected_records(
            self.session,
            _TARGET,
            dict(owner=owner, **target.model_dump()),
        )

    async def deletion_meters(self, owner, target):
        query = text(
            "WITH targets AS ("
            + _TARGET
            + ")"
            + _CALLS
            + SCRIPT_METERS
            + """
            WHERE c.id IN (SELECT id FROM calls)
              AND (h.id IS NOT NULL OR d.id IS NOT NULL OR o.ref IS NOT NULL OR c.status='succeeded')
        """
        )
        rows = await self.session.stream(
            query, dict(owner=owner, **target.model_dump())
        )
        try:
            async for row in rows.mappings():
                yield dict(row)
        finally:
            await rows.close()

    async def program_receipt(self, owner, operation, *, lock=False):
        if lock:
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,140))"),
                dict(key=f"program-change:{owner}:{operation}"),
            )
        row = (
            (
                await self.session.execute(
                    text(_RECEIPT + " AND c.operation_id=:op"),
                    dict(owner=owner, op=operation),
                )
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row else None

    async def latest_program_receipt(self, owner, target, revision):
        row = (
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
        return dict(row)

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
                  withdrawn_at=CASE WHEN :action IN ('withdraw','delete') THEN coalesce(s.withdrawn_at,stamp.at) END,
                  deletion_id=CASE WHEN :action='delete' THEN CAST(:operation_id AS uuid) END,
                  cleanup_after=CASE WHEN :action='delete' THEN stamp.at END
              FROM stamp
              WHERE s.owner_actor_id=:owner AND s.source_id=:source_id AND s.version=:version
                AND s.kind='script' AND s.digest=:digest AND s.control_revision=:revision
                AND (s.withdrawn_at IS NULL OR :action='delete') AND s.deletion_id IS NULL
              RETURNING s.owner_actor_id,s.source_id,s.version,s.digest,s.control_revision,s.control_changed_at,s.disabled_at
            ), stopped AS (
              UPDATE workbench_program_environment_requests r
              SET state='stopped',revision=r.revision+1,updated_at=c.control_changed_at
              FROM changed c WHERE :action='withdraw' AND r.owner_actor_id=c.owner_actor_id
                AND r.source_id=c.source_id AND r.source_version=c.version AND r.source_digest=c.digest
                AND r.state IN ('pending','reviewing','preparing','verification')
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

    async def claim_program_deletions(self):
        # A failed transaction or dead worker leaves the same deletion due again.
        row = (
            (
                await self.session.execute(
                    text("""
            WITH due AS (
                SELECT owner_actor_id,source_id,version FROM workbench_registry_sources
                WHERE cleanup_after<=now()
                ORDER BY cleanup_after,owner_actor_id,source_id,version
                LIMIT 20 FOR UPDATE SKIP LOCKED
            )
            UPDATE workbench_registry_sources s SET cleanup_after=now()+interval '30 seconds'
            FROM due d WHERE s.owner_actor_id=d.owner_actor_id AND s.source_id=d.source_id
              AND s.version=d.version
            RETURNING s.owner_actor_id,s.source_id,s.version,s.digest,s.deletion_id
        """)
                )
            )
            .mappings()
            .all()
        )
        return [dict(item) for item in row]

    async def erase_program(self, owner, deletion):
        result = await self.session.execute(
            text("""
            UPDATE workbench_registry_sources SET content=NULL,erased_at=clock_timestamp(),cleanup_after=NULL
            WHERE owner_actor_id=:owner AND source_id=:source AND version=:version
              AND digest=:digest AND control_revision=:revision AND deletion_id=:operation
              AND withdrawn_at IS NOT NULL AND erased_at IS NULL AND kind='script'
            RETURNING deletion_id
        """),
            dict(
                owner=owner,
                source=deletion.source_id,
                version=deletion.version,
                digest=deletion.digest,
                revision=deletion.revision,
                operation=deletion.operation_id,
            ),
        )
        if result.scalar_one_or_none() != deletion.operation_id:
            raise StaleStateVersion("Deletion no longer matches the confirmed version")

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
