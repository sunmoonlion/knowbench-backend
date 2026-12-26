"""PostgreSQL storage for staff review, independent of the program source reader."""

import json

from sqlalchemy import text

from app.application.ports.environments import ReviewRequest
from app.domain.security.staff_policy import VERSION
from app.domain.workbench.capabilities import digest
from app.domain.workbench.environment_review import BASELINE, CLOUD_SCOPE

_SELECT = """
 SELECT r.id, r.revision, r.state, r.reviewer, r.environment, r.preparation_id,
        r.public_reason, r.submitted_at, r.owner_actor_id, u.issuer, u.organization, u.subject,
        c.id AS check_id,c.image,c.completed_at,p.base_revision,p.requirements,p.requirements_digest
 FROM workbench_program_environment_requests r
 LEFT JOIN workbench_environment_preparations p ON p.id=r.preparation_id
 LEFT JOIN workbench_environment_checks c ON c.preparation_id=p.id AND c.state='passed'
 JOIN auth_user u ON u.id=r.owner_actor_id AND u.active AND u.surface='web'
 JOIN workbench_registry_sources s ON s.owner_actor_id=r.owner_actor_id
   AND s.source_id=r.source_id AND s.version=r.source_version AND s.digest=r.source_digest
   AND s.kind='script' AND s.withdrawn_at IS NULL
   AND s.program_contract->'environment'=r.environment
 WHERE r.owner_actor_id<>:who AND r.environment->>'runtime'='python'
"""
_STATES = {
    "pending": ["pending", "reviewing"],
    "preparing": ["preparing"],
    "verification": ["verification"],
    "closed": ["unavailable", "ready", "disabled", "stopped"],
}


async def release_reviews(db, actor):
    """Only a confirmed removal of the job releases open assignments."""
    async with db.begin():
        await db.execute(
            text("""
                WITH prior AS (
                    SELECT id, reviewer, state FROM workbench_program_environment_requests
                    WHERE reviewer=:actor AND state IN ('reviewing','preparing','verification')
                    ORDER BY id FOR UPDATE
                ), released AS (
                    UPDATE workbench_program_environment_requests r
                    SET reviewer=NULL, revision=r.revision+1, updated_at=clock_timestamp(),
                        state=CASE WHEN r.state='reviewing' THEN 'pending' ELSE r.state END
                    FROM prior WHERE r.id=prior.id
                    RETURNING r.id,r.revision,prior.reviewer,prior.state
                )
                INSERT INTO workbench_environment_releases
                    (request_id,revision,prior_reviewer,prior_state,policy_version)
                SELECT id,revision,reviewer,state,:policy FROM released
            """),
            dict(actor=actor, policy=VERSION),
        )


class EnvironmentReviews:
    def __init__(self, db):
        self.db = db

    def transaction(self):
        return self.db.begin()

    async def page(self, who, *, manager, queue, search, cursor, since, until, limit):
        clauses = ["r.state=ANY(CAST(:states AS text[]))"]
        params = dict(who=who, states=_STATES[queue], limit=limit)
        if manager:
            clauses.append(
                "r.reviewer IS NOT NULL AND r.state IN ('reviewing','preparing','verification')"
            )
        else:
            clauses.append("(r.reviewer IS NULL OR r.reviewer=:who)")
        if search:
            clauses.append("""(
                strpos(r.id::text, lower(:search)) > 0 OR
                strpos(lower(concat_ws(' ',r.environment->>'runtime', r.environment->>'version')), lower(:search)) > 0
                OR EXISTS(SELECT FROM jsonb_array_elements_text(r.environment->'dependencies') d(name)
                           WHERE strpos(lower(d.name),lower(:search))>0)
            )""")
            params["search"] = search
        if since:
            clauses.append("r.submitted_at>=:since")
            params["since"] = since
        if until:
            clauses.append("r.submitted_at<:until")
            params["until"] = until
        if cursor:
            clauses.append("(r.submitted_at,r.id)>(:stamp,:after)")
            params.update(stamp=cursor.submitted_at, after=cursor.request_id)
        rows = await self.db.execute(
            text(
                _SELECT
                + " AND "
                + " AND ".join(clauses)
                + " ORDER BY r.submitted_at,r.id LIMIT :limit"
            ),
            params,
        )
        row = rows.mappings().all()
        return [ReviewRequest.model_validate(item) for item in row]

    async def current_rows(self, who, ids):
        rows = await self.db.execute(
            text(
                _SELECT
                + " AND r.id=ANY(CAST(:ids AS uuid[])) ORDER BY r.submitted_at, r.id"
            ),
            dict(who=who, ids=ids),
        )
        row = rows.mappings().all()
        return [ReviewRequest.model_validate(item) for item in row]

    async def get(self, who, request, *, lock=False):
        sql = _SELECT + " AND r.id=:rid"
        if lock:
            sql += " FOR UPDATE OF r FOR SHARE OF s,u"
        row = (
            (await self.db.execute(text(sql), dict(who=who, rid=request)))
            .mappings()
            .one_or_none()
        )
        return ReviewRequest.model_validate(row) if row else None

    async def receipt(self, who, operation, *, lock=False):
        if lock:
            await self.db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,136))"),
                dict(key=f"environment-review:{who}:{operation}"),
            )
        row = (
            (
                await self.db.execute(
                    text("""
            SELECT request_id,operation_id,revision,action,request_digest,role
            FROM workbench_environment_decisions
            WHERE actor_id=:who AND operation_id=:op
        """),
                    dict(who=who, op=operation),
                )
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row else None

    async def prepare(self, requirements):
        params = dict(
            scope=CLOUD_SCOPE,
            base=BASELINE.fingerprint(),
            data=json.dumps(requirements),
            digest=digest(requirements),
        )
        job = await self.db.scalar(
            text("""
            INSERT INTO workbench_environment_preparations
              (scope,base_revision,requirements,requirements_digest)
            VALUES (:scope,:base,CAST(:data AS jsonb),:digest)
            ON CONFLICT (scope,base_revision,requirements_digest) DO NOTHING
            RETURNING id
        """),
            params,
        )
        if job is None:
            job = await self.db.scalar(
                text("""
                SELECT id FROM workbench_environment_preparations
                WHERE scope=:scope AND base_revision=:base AND requirements_digest=:digest
                  AND requirements=CAST(:data AS jsonb) FOR UPDATE
            """),
                params,
            )
        if job is None:
            raise RuntimeError("Cannot identify the exact environment preparation")
        passed = await self.db.scalar(
            text("""
                SELECT id FROM workbench_environment_checks
                WHERE preparation_id=:job AND state='passed'
            """),
            dict(job=job),
        )
        return job, passed

    async def record(
        self,
        row,
        *,
        who,
        role,
        body,
        proof,
        reviewer,
        state,
        reason,
        job,
        check,
        recipient,
    ):
        params = dict(
            actor=who,
            role=role,
            policy=VERSION,
            request=row.id,
            prior=row.reviewer,
            expected=row.revision,
            operation=body.operation_id,
            proof=proof,
            reviewer=reviewer,
            action=body.action,
            check_id=getattr(body, "check_id", None),
            state=state,
            reason=reason,
            job=job,
            check=check,
            recipient=recipient,
        )
        row = (
            (
                await self.db.execute(
                    text("""
            WITH changed AS (
                UPDATE workbench_program_environment_requests
                SET reviewer=:reviewer, state=:state, preparation_id=:job, public_reason=:reason,
                    revision=revision+1, updated_at=clock_timestamp()
                WHERE id=:request AND revision=:expected AND reviewer IS NOT DISTINCT FROM :prior
                RETURNING id, revision, reviewer, preparation_id, public_reason
            )
            INSERT INTO workbench_environment_decisions (
                actor_id, operation_id, request_id, revision, request_digest, action, prior_reviewer,
                reviewer, preparation_id, public_reason, role, policy_version, conflict_check, recipient_check, check_id
            )
            SELECT :actor,:operation,id,revision,:proof,:action,:prior,reviewer,
                   preparation_id,public_reason,:role,:policy,:check,:recipient,:check_id FROM changed
            RETURNING request_id,operation_id,revision,action
        """),
                    params,
                )
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row else None
