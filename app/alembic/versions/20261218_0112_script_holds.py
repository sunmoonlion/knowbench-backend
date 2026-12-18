"""Preserve a single funding decision across worker restarts and operator changes."""

import sqlalchemy as sa

from alembic import op

revision = "20261218_0112"
down_revision = "20261218_0111"


def upgrade():
    op.execute("""
      CREATE TABLE workbench_script_funding (
        reference uuid PRIMARY KEY,
        request jsonb NOT NULL CHECK(jsonb_typeof(request)='object'),
        reservation uuid UNIQUE,
        state text NOT NULL CHECK(state IN
          ('pending','held','uncertain','unknown','not_started','settle','spent','released')),
        proof text,
        issue text,
        amount numeric(24,6),
        checks bigint NOT NULL DEFAULT 0,
        next_check timestamptz DEFAULT clock_timestamp(),
        CHECK((state IN ('pending','uncertain','not_started','settle'))=(next_check IS NOT NULL)),
        CHECK((state='spent')=(amount IS NOT NULL))
      )
    """)
    op.execute("""CREATE INDEX workbench_script_funding_due ON workbench_script_funding(next_check,reference)
         WHERE next_check IS NOT NULL""")
    # The work ledger retains this cancellation proof. It is not consumption.
    op.execute("""
      DELETE FROM workbench_usage_outbox u USING workbench_budget_ledger b
      WHERE b.entry='consume' AND b.script_call_id=u.ref AND u.ack IS NULL
       AND b.amount=0 AND (b.script_evidence ? 'stage' OR
          b.script_evidence#>>'{meter,reason}' IS NOT NULL)
       AND b.script_evidence#>>'{meter,started_at}' IS NULL
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_script_funding IN ACCESS EXCLUSIVE MODE")
    if (
        op.get_bind()
        .execute(sa.text("SELECT EXISTS(SELECT FROM workbench_script_funding)"))
        .scalar_one()
    ):
        raise RuntimeError("Keep the original script funding decision")
    op.execute("""
      INSERT INTO workbench_usage_outbox(ref,owner,occurred,fact)
      SELECT m.* FROM workbench_meter_facts m
      JOIN workbench_budget_ledger b ON b.script_call_id=m.ref AND b.entry='consume'
      WHERE b.amount=0 AND (b.script_evidence ? 'stage' OR
          b.script_evidence#>>'{meter,reason}' IS NOT NULL)
       AND b.script_evidence#>>'{meter,started_at}' IS NULL
      ON CONFLICT(ref) DO NOTHING
    """)
    op.drop_table("workbench_script_funding")
