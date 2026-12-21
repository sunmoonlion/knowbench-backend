"""One immutable assignment per downloaded original, with separate receipt and cleanup."""

from alembic import op

revision = "20261221_0157"
down_revision = "20261221_0156"


def upgrade():
    op.execute("""
        ALTER TABLE workbench_program_inbox
        ADD COLUMN trial_task_id uuid REFERENCES workbench_tasks(id),
        ADD COLUMN program_received_at timestamptz,
        ADD CONSTRAINT program_assignment_after_receipt CHECK (
            (trial_task_id IS NULL OR received_at IS NOT NULL)
            AND (program_received_at IS NULL OR
                 (trial_task_id IS NOT NULL AND cleared_at IS NOT NULL))
        )
    """)
    op.execute("""CREATE INDEX program_inbox_trial ON workbench_program_inbox(trial_task_id)
                  WHERE trial_task_id IS NOT NULL""")
    op.execute("DROP INDEX program_inbox_owner")
    op.execute("""CREATE INDEX program_inbox_owner ON workbench_program_inbox(owner_actor_id,call_id)
                  WHERE status='staged' AND trial_task_id IS NULL""")


def downgrade():
    op.execute("LOCK TABLE workbench_program_inbox IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_inbox WHERE trial_task_id IS NOT NULL)
        THEN RAISE EXCEPTION 'Keep approved trial assignments and receipt evidence';
        END IF;
    END $$""")
    op.execute("DROP INDEX program_inbox_owner")
    op.execute("""CREATE INDEX program_inbox_owner ON workbench_program_inbox(owner_actor_id,expires_at)
                  WHERE status='staged'""")
    op.execute("""ALTER TABLE workbench_program_inbox
        DROP COLUMN program_received_at, DROP COLUMN trial_task_id""")
