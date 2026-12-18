"""Capture original evidence in the business transaction. Lease outside network I/O."""

import json

from sqlalchemy import text


async def capture(db, reference, connection=None):
    result = await db.execute(
        text("""
        INSERT INTO workbench_usage_outbox(ref,owner,occurred,fact)
        SELECT ref,owner,occurred, fact || jsonb_strip_nulls(jsonb_build_object(
               'connection',cast(:connection AS uuid)))
        FROM workbench_meter_facts WHERE ref=:ref
        ON CONFLICT(ref) DO NOTHING
    """),
        dict(ref=reference, connection=connection),
    )
    if result.rowcount == 0 and not await db.scalar(
        text("SELECT 1 FROM workbench_usage_outbox WHERE ref=:ref"), dict(ref=reference)
    ):
        raise ValueError("Missing original usage evidence")


class UsageQueue:
    def __init__(self, sessions):
        self.sessions = sessions

    async def claim(self):
        async with self.sessions() as db, db.begin():
            row = (
                (
                    await db.execute(
                        text("""
                WITH due AS (
                  SELECT ref FROM workbench_usage_outbox
                  WHERE next_check<=statement_timestamp()
                  ORDER BY next_check,ref LIMIT 1 FOR UPDATE SKIP LOCKED
                ), leased AS (
                  UPDATE workbench_usage_outbox u
                  SET attempts=attempts+1,next_check=clock_timestamp()+interval '1 minute',
                      issue='awaiting_ack'
                  FROM due WHERE u.ref=due.ref RETURNING u.*
                )
                SELECT l.*,a.issuer,a.subject FROM leased l
                LEFT JOIN auth_user a ON a.id=l.owner AND a.surface='web'
            """)
                    )
                )
                .mappings()
                .one_or_none()
            )
            return dict(row) if row else None

    async def finish(self, row, ack, issue):
        async with self.sessions() as db, db.begin():
            await db.execute(
                text("""
                UPDATE workbench_usage_outbox SET ack=cast(:ack AS jsonb),issue=:issue,
                  next_check=CASE WHEN cast(:ack AS jsonb) IS NULL THEN
                   clock_timestamp()+least(3600,power(2,least(12,attempts)))*interval '1 second'
                   ELSE NULL END
                WHERE ref=:ref AND attempts=:attempts AND ack IS NULL
            """),
                dict(
                    ref=row["ref"],
                    attempts=row["attempts"],
                    issue=issue,
                    ack=json.dumps(ack.model_dump(mode="json")) if ack else None,
                ),
            )
