"""Original workbench report, assignment-scoped evidence and customer feedback."""

from alembic import op

revision = "20261216_0084"
down_revision = "20261215_0083"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE runtime_issue ALTER COLUMN task_id DROP NOT NULL,
            ALTER COLUMN task_revision DROP NOT NULL, ALTER COLUMN step_index DROP NOT NULL,
            ADD COLUMN turn_request_id uuid,
            ADD COLUMN source_session uuid REFERENCES workbench_sessions(id),
            ADD COLUMN facts jsonb NOT NULL DEFAULT '{}',
            ADD COLUMN closed_at timestamptz,
            ADD CONSTRAINT runtime_issue_one_origin CHECK (
                (task_id IS NOT NULL AND task_revision IS NOT NULL AND step_index IS NOT NULL
                    AND turn_request_id IS NULL AND source_session IS NULL) OR
                (task_id IS NULL AND task_revision IS NULL AND step_index IS NULL
                    AND turn_request_id IS NOT NULL AND attempt_id IS NULL)),
            ADD UNIQUE (owner_id, turn_request_id, category)
    """)
    op.execute("""
        ALTER TABLE runtime_issue_source ADD COLUMN explanation text,
            ADD COLUMN request_digest text
    """)
    op.execute("""
        ALTER TABLE runtime_issue_event DROP CONSTRAINT runtime_issue_event_action_check,
            ADD CONSTRAINT runtime_issue_event_action_check CHECK (action IN (
                'report','claim','handover','revoked','expired','conflict',
                'ask','answer','withdraw','finding','close'))
    """)
    op.execute("""
        CREATE TABLE runtime_issue_feedback (
            issue_id uuid NOT NULL, revision bigint NOT NULL,
            evidence_id uuid, message text NOT NULL, next_step text,
            piece text CHECK(piece IN ('status','receipt')), fragment jsonb,
            unavailable boolean NOT NULL DEFAULT false,
            PRIMARY KEY(issue_id,revision),
            FOREIGN KEY(issue_id,revision) REFERENCES runtime_issue_event(issue_id,revision)
        )
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            LOCK TABLE runtime_issue,runtime_issue_event,runtime_issue_source,runtime_issue_feedback IN ACCESS EXCLUSIVE MODE;
            IF EXISTS(SELECT FROM runtime_issue WHERE turn_request_id IS NOT NULL OR closed_at IS NOT NULL)
              OR EXISTS(SELECT FROM runtime_issue_feedback)
              OR EXISTS(SELECT FROM runtime_issue_source WHERE request_digest IS NOT NULL OR explanation IS NOT NULL) THEN
                RAISE EXCEPTION 'Preserve the original issue and its evidence';
            END IF;
        END $$
    """)
    op.drop_table("runtime_issue_feedback")
    op.execute("""
        ALTER TABLE runtime_issue_event DROP CONSTRAINT runtime_issue_event_action_check,
            ADD CONSTRAINT runtime_issue_event_action_check CHECK (action IN (
                'report','claim','handover','revoked','expired','conflict'))
    """)
    op.execute(
        "ALTER TABLE runtime_issue_source DROP COLUMN request_digest,DROP COLUMN explanation"
    )
    op.execute("""
        ALTER TABLE runtime_issue DROP CONSTRAINT runtime_issue_one_origin,
            DROP COLUMN turn_request_id, DROP COLUMN source_session,DROP COLUMN facts,
            DROP COLUMN closed_at, ALTER COLUMN task_id SET NOT NULL,
            ALTER COLUMN task_revision SET NOT NULL, ALTER COLUMN step_index SET NOT NULL
    """)
