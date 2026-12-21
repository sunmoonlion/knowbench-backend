"""Bind each model debit to its own turn, including a late receipt."""

from alembic import op

revision = "20261221_0159"
down_revision = "20261221_0158"


def upgrade():
    op.execute("""ALTER TABLE workbench_budget_ledger
        ADD COLUMN model_turn_id text,
        ADD CONSTRAINT ck_budget_model_turn CHECK (
          model_turn_id IS NULL OR
          (entry='consume' AND attempt_id IS NOT NULL AND script_call_id IS NULL
           AND btrim(model_turn_id)<>''))""")
    # Never infer a mapping from row order, timestamps or identical prices.
    op.execute("""WITH single_debit AS (
          SELECT task_id,attempt_id FROM workbench_budget_ledger
          WHERE entry='consume' AND script_call_id IS NULL AND attempt_id IS NOT NULL
          GROUP BY task_id,attempt_id HAVING count(*)=1
        )
        UPDATE workbench_budget_ledger b SET model_turn_id=a.refs->>'runtime_turn_id'
        FROM workbench_attempts a JOIN single_debit d
          ON d.task_id=a.task_id AND d.attempt_id=a.id
        WHERE b.task_id=a.task_id AND b.attempt_id=a.id
          AND b.entry='consume' AND b.script_call_id IS NULL
          AND btrim(a.refs->>'runtime_turn_id')<>''
          AND a.turn_ids=jsonb_build_array(a.refs->>'runtime_turn_id')
          AND NOT (a.refs ? 'usage_pending')
          AND (NOT (a.refs ? 'instruction_request') OR
              (a.refs#>>'{instruction_request,turn_id}'=a.refs->>'runtime_turn_id'
               AND a.refs#>>'{instruction_usage,turn_id}'=a.refs->>'runtime_turn_id'))""")


def downgrade():
    op.execute("LOCK TABLE workbench_budget_ledger IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_budget_ledger WHERE model_turn_id IS NOT NULL)
        THEN RAISE EXCEPTION 'Keep model turn receipts';
        END IF;
    END $$""")
    op.execute("ALTER TABLE workbench_budget_ledger DROP COLUMN model_turn_id")
