"""Only an acknowledged original hold opens the script dispatch gate."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.script_holds import ScriptHold
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import IdempotencyConflict
from app.domain.workbench.execution_receipts import funding_proof, unstarted


async def request_hold(db, reference, quote):
    src = (
        await db.execute(
            text("""
      SELECT u.issuer,u.subject,t.id task,c.attempt_id,c.digest,
            coalesce(m.root_id,t.id) AS work,
            (t.pack_source IN ('knowlab-test','formal-test') OR s.origin='knowlab-test'
               OR EXISTS(SELECT FROM workbench_test_cases k
                   WHERE k.task_id=t.id OR k.session_id=s.id)
               OR EXISTS(SELECT FROM workbench_projects p
                   WHERE p.id=s.project_id AND p.purpose='knowlab-test')) AS trial,
            s.kind,t.pack_source='program-trial' AS program_trial
      FROM workbench_calls c
      JOIN workbench_tasks t ON t.id=c.task_id AND t.owner_actor_id=c.owner_actor_id
      JOIN workbench_sessions s ON s.id=c.session_id AND s.owner_actor_id=t.owner_actor_id
      JOIN auth_user u ON u.id=t.owner_actor_id AND u.surface='web' AND u.active
      LEFT JOIN workbench_budget_members m ON m.task_id=t.id
      WHERE c.id=:ref AND c.status='pending_dispatch'
    """),
            dict(ref=reference),
        )
    ).one_or_none()
    if not src:
        raise IdempotencyConflict("No original funding authority")
    spec = ScriptHold(
        simulated=True,
        issuer=src.issuer,
        subject=src.subject,
        work=src.work,
        reference=UUID(str(reference)),
        task=src.task,
        attempt=src.attempt_id,
        application="knowlab" if src.trial else "knowbench",
        scene="trial"
        if src.trial or src.program_trial
        else "expert"
        if src.kind == "expert"
        else "work",
        currency=quote["currency"],
        maximum=format(Decimal(quote["maximum"]), "f"),
        rate=format(Decimal(quote["per_container_second"]), "f"),
        tariff=quote["tariff_digest"].removeprefix("sha256:"),
        authorization=digest([str(reference), src.digest, quote]),
    )
    await db.execute(
        text("""
       INSERT INTO workbench_script_funding (reference,request,state)
       VALUES(:ref,cast(:request AS jsonb),'pending')
    """),
        dict(ref=reference, request=spec.model_dump_json()),
    )


async def outcome(db, reference, evidence, amount):
    meter = evidence.get("meter") or {}
    before = unstarted(evidence)
    if before and (
        amount or str(evidence.get("run_id") or meter.get("run_id")) != str(reference)
    ):
        raise IdempotencyConflict("Not-started evidence differs from the original")
    await db.execute(
        text("""
       UPDATE workbench_script_funding SET state=:step, next_check=clock_timestamp(),
                checks=0,proof=:proof,issue=NULL
       WHERE reference=:ref AND state IN ('pending','held','uncertain','unknown')
    """),
        dict(
            step="not_started" if before else "settle",
            proof=funding_proof(evidence),
            ref=reference,
        ),
    )
    return not before


# The same evidence is required for the owner's history and before erasure.
# Project no account credentials, program content or input values.
SCRIPT_METERS = """
    SELECT c.id,c.session_id,c.task_id,c.attempt_id,c.status,c.digest,
      c.detail->'script_quote' AS tariff,h.amount AS held,
      h.script_evidence AS quote,d.script_evidence AS usage,d.amount,
      h.task_id=c.task_id AND h.attempt_id=c.attempt_id
        AND d.task_id=c.task_id AND d.attempt_id=c.attempt_id
        AND h.amount=d.amount+coalesce(l.amount,0)
        AND (l.id IS NULL OR (l.task_id=c.task_id AND l.attempt_id=c.attempt_id
             AND l.script_evidence=d.script_evidence)) AS balanced,
      o.ref,o.fact,o.ack,o.occurred,o.issue,
      o.owner=c.owner_actor_id AND o.occurred=d.created_at
        AND o.fact->>'stream'=encode(sha256(uuid_send(c.id)),'hex') AND EXISTS (
          SELECT FROM workbench_meter_facts m
          WHERE m.ref=o.ref AND m.owner=o.owner AND m.fact=o.fact
        ) AS original,
      f.state AS funding,f.issue AS funding_issue,f.amount AS settled,f.proof,
      f.request->>'authorization' AS authorization,f.reservation
    FROM workbench_calls c
    LEFT JOIN workbench_budget_ledger h ON h.script_call_id=c.id AND h.entry='reserve'
    LEFT JOIN workbench_budget_ledger d ON d.script_call_id=c.id AND d.entry='consume'
    LEFT JOIN workbench_budget_ledger l ON l.script_call_id=c.id AND l.entry='release'
    LEFT JOIN workbench_usage_outbox o ON o.ref=c.id
    LEFT JOIN workbench_script_funding f ON f.reference=c.id
"""


class ScriptHolds:
    session: AsyncSession

    async def script_meters(self, owner, call_ids):
        result = await self.session.execute(
            text(
                SCRIPT_METERS
                + """
                WHERE c.owner_actor_id=:owner AND c.kind='tool'
                  AND c.id=ANY(CAST(:calls AS uuid[]))
                  AND c.detail->>'execution_kind' IN ('registry_script','formal_script')
            """
            ),
            dict(owner=owner, calls=call_ids),
        )
        return [dict(row) for row in result.mappings()]

    async def funding_ready(self, reference):
        return bool(
            await self.session.scalar(
                text("""
            SELECT 1 FROM workbench_script_funding WHERE reference=:ref
              AND state='held' AND reservation IS NOT NULL FOR UPDATE
        """),
                dict(ref=reference),
            )
        )

    async def funding_unknown(self, reference):
        await self.session.execute(
            text("""
            UPDATE workbench_script_funding SET state='uncertain',checks=0,
                   proof=:proof,next_check=clock_timestamp()
            WHERE reference=:ref AND state='held'
        """),
            dict(ref=reference, proof=digest([str(reference), "unknown"])),
        )


class HoldQueue:
    def __init__(self, sessions):
        self.sessions = sessions

    async def claim(self):
        async with self.sessions() as db, db.begin():
            row = (
                (
                    await db.execute(
                        text("""
                WITH due AS (
                  SELECT reference FROM workbench_script_funding f
                  WHERE next_check<=statement_timestamp()
                    AND (state!='settle' OR EXISTS(SELECT FROM workbench_usage_outbox o
                        WHERE o.ref=f.reference AND o.ack IS NOT NULL))
                  ORDER BY next_check,reference LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                UPDATE workbench_script_funding f SET checks=checks+1,
                    next_check=clock_timestamp()+interval '1 minute'
                FROM due WHERE f.reference=due.reference RETURNING f.*
            """)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if not row:
                return None
            claimed = dict(row)
            if claimed["state"] == "settle":
                meter = await db.execute(
                    text(SCRIPT_METERS + " WHERE c.id=:ref"),
                    dict(ref=claimed["reference"]),
                )
                row = meter.mappings().one_or_none()
                claimed["meter"] = dict(row) if row else None
            return claimed

    async def finish(self, row, state, issue, reply):
        async with self.sessions() as db, db.begin():
            await db.execute(
                text("""
                UPDATE workbench_script_funding SET state=:next_state,issue=:issue,
                   reservation=coalesce(reservation,:id),amount=:amount,
                   next_check=CASE WHEN :retry THEN clock_timestamp()+interval '15 seconds' END
                WHERE reference=:ref AND state=:stage AND checks=:checks
            """),
                dict(
                    ref=row["reference"],
                    checks=row["checks"],
                    stage=row["state"],
                    next_state=state,
                    retry=issue is not None,
                    issue=issue,
                    id=reply.reservation if reply else None,
                    amount=Decimal(reply.amount) if reply and reply.amount else None,
                ),
            )
