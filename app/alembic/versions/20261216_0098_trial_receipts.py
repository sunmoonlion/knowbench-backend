"""Keep the original trial mapping and bounded evidence beyond body expiration."""

from alembic import op

revision = "20261216_0098"
down_revision = "20261216_0097"


def upgrade() -> None:
    for key in ("session_id", "task_id"):
        op.create_index("ix_trial_case_" + key, "workbench_test_cases", [key])
    op.execute("""ALTER TABLE workbench_test_cases ADD COLUMN retained_receipt jsonb,
        ADD CONSTRAINT ck_trial_receipt CHECK (retained_receipt IS NULL OR
            (jsonb_typeof(retained_receipt)='object' AND retained_receipt ? 'sealed_at'
             AND jsonb_typeof(retained_receipt->'calls')='array'))""")
    op.execute("""CREATE INDEX ix_calls_unsettled ON workbench_calls (updated_at,session_id)
        WHERE kind='tool' AND status IN ('dispatching','awaiting_approval','expired')""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_test_cases WHERE retained_receipt IS NOT NULL) THEN
            RAISE EXCEPTION 'Trial receipts must remain accessible. Repair forward';
        END IF;
    END $$""")
    for key in ("session_id", "task_id"):
        op.drop_index("ix_trial_case_" + key, table_name="workbench_test_cases")
    op.drop_index("ix_calls_unsettled", table_name="workbench_calls")
    op.drop_column("workbench_test_cases", "retained_receipt")
