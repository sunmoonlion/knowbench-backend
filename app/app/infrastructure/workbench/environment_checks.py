"""A check holds no database locks during container execution or metering."""

import json

from sqlalchemy import text

from app.application.ports.environments import BuildCheck, BuildJob
from app.domain.security.staff_policy import VERSION
from app.domain.workbench.environment_review import BASELINE, CLOUD_SCOPE

_JOBS = """
 SELECT p.*, c.id AS check_id,c.state,c.reason,c.revision,c.image,c.submitted_at,c.completed_at
 FROM workbench_environment_preparations p
 LEFT JOIN LATERAL (
   SELECT * FROM workbench_environment_checks
   WHERE preparation_id=p.id ORDER BY revision DESC LIMIT 1
 ) c ON true
 WHERE p.scope=:scope AND p.base_revision=:base
   AND p.requirements_digest=ANY(CAST(:digests AS text[]))
   AND (c.state IN ('checking','cleaning','passed') OR EXISTS (
     SELECT FROM workbench_program_environment_requests r
     WHERE r.preparation_id=p.id AND r.state='preparing'
   ))
 ORDER BY p.requested_at,p.id
"""


class EnvironmentChecks:
    def __init__(self, db):
        self.db = db

    def transaction(self):
        return self.db.begin()

    async def jobs(self, digests):
        row = (
            (
                await self.db.execute(
                    text(_JOBS),
                    dict(
                        scope=CLOUD_SCOPE, base=BASELINE.fingerprint(), digests=digests
                    ),
                )
            )
            .mappings()
            .all()
        )
        return [BuildJob.model_validate(item) for item in row]

    async def lock_job(self, job, requirements_digest):
        # Acquire in a separate statement so the latest check is read *after*
        # the competing transaction commits, even at READ COMMITTED.
        await self.db.execute(
            text("""
            SELECT id FROM workbench_environment_preparations
            WHERE id=:job AND requirements_digest=:requirements FOR UPDATE
        """),
            dict(job=job, requirements=requirements_digest),
        )
        return next(
            (row for row in await self.jobs([requirements_digest]) if row.id == job),
            None,
        )

    async def receipt(self, actor, operation, *, lock=False):
        if lock:
            await self.db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,138))"),
                dict(key=f"environment-check:{actor}:{operation}"),
            )
        row = (
            (
                await self.db.execute(
                    text("""
            SELECT *,id AS check_id FROM workbench_environment_checks
            WHERE actor_id=:actor AND operation_id=:operation
        """),
                    dict(actor=actor, operation=operation),
                )
            )
            .mappings()
            .one_or_none()
        )
        return BuildCheck.model_validate(row) if row else None

    async def reserve(self, actor, body, job, image, executor, challenge):
        row = (
            (
                await self.db.execute(
                    text("""
            INSERT INTO workbench_environment_checks
                (actor_id,operation_id,policy_version,preparation_id,revision,
                 grant_digest,executor_digest,image,challenge)
            VALUES (:actor,:op,:policy,:job,:revision,:grant,:executor,CAST(:image AS jsonb),:challenge)
            RETURNING *
        """),
                    dict(
                        actor=actor,
                        op=body.operation_id,
                        policy=VERSION,
                        job=job.id,
                        revision=body.revision,
                        grant=body.grant_digest,
                        executor=executor,
                        image=image.model_dump_json(),
                        challenge=challenge,
                    ),
                )
            )
            .mappings()
            .one()
        )
        return BuildCheck.model_validate(row)

    async def due(self, executor):
        async with self.transaction():
            row = (
                (
                    await self.db.execute(
                        text("""
                UPDATE workbench_environment_checks
                SET poll_after=clock_timestamp()+interval '90 seconds'
                WHERE id=(
                    SELECT id FROM workbench_environment_checks
                    WHERE executor_digest=:executor AND poll_after<=clock_timestamp()
                    ORDER BY poll_after LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                RETURNING *
            """),
                        dict(executor=executor),
                    )
                )
                .mappings()
                .one_or_none()
            )
            return BuildCheck.model_validate(row) if row else None

    async def defer(self, run, seconds):
        async with self.transaction():
            await self.db.execute(
                text("""
                UPDATE workbench_environment_checks
                SET poll_after=clock_timestamp()+:seconds * interval '1 second'
                WHERE id=:run AND completed_at IS NULL
            """),
                dict(run=run, seconds=seconds),
            )

    async def measured(self, run, evidence, reason):
        async with self.transaction():
            row = (
                (
                    await self.db.execute(
                        text("""
                UPDATE workbench_environment_checks
                SET state='cleaning',evidence=CAST(:data AS jsonb),reason=:reason
                WHERE id=:run AND state='checking'
                RETURNING *
            """),
                        dict(run=run, reason=reason, data=json.dumps(evidence)),
                    )
                )
                .mappings()
                .one_or_none()
            )
            return BuildCheck.model_validate(row) if row else None

    async def finish(self, check, *, not_created=None):
        async with self.transaction():
            await self.db.execute(
                text("""
                SELECT id FROM workbench_environment_preparations WHERE id=:job FOR UPDATE
            """),
                dict(job=check.preparation_id),
            )
            failed = not_created or check.reason
            done = await self.db.scalar(
                text("""
                UPDATE workbench_environment_checks SET
                    state=:state, reason=:reason, completed_at=clock_timestamp(), poll_after=NULL
                WHERE id=:run AND state=:prior AND preparation_id=:job
                RETURNING id
            """),
                dict(
                    run=check.id,
                    job=check.preparation_id,
                    reason=failed,
                    prior="checking" if not_created else "cleaning",
                    state="failed" if failed else "passed",
                ),
            )
            if done and not failed:
                await self.db.execute(
                    text("""
                    WITH waiting AS (
                        SELECT id FROM workbench_program_environment_requests
                        WHERE preparation_id=:job AND state='preparing' ORDER BY id FOR UPDATE
                    )
                    UPDATE workbench_program_environment_requests r
                    SET state='verification',revision=revision+1,updated_at=clock_timestamp()
                    FROM waiting WHERE r.id=waiting.id
                """),
                    dict(job=check.preparation_id),
                )
