"""Keep workshop candidates out of personal drafts, even after registration."""

from alembic import op

revision = "20261220_0151"
down_revision = "20261220_0150"


def upgrade():
    op.execute("""
        ALTER TABLE workbench_program_drafts
        ADD COLUMN workdraft_id uuid,
        ADD COLUMN adoption_basis text,
        ADD CONSTRAINT workshop_candidate_origin CHECK (
            workdraft_id IS NULL OR origin_id IS NULL
        ),
        ADD CONSTRAINT workshop_candidate_adoption CHECK (
            (workdraft_id IS NOT NULL AND saved_id IS NOT NULL)
                = (adoption_basis IS NOT NULL)
            AND (adoption_basis IS NULL OR adoption_basis ~ '^[a-f0-9]{64}$')
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_program_workshop_candidate
        ON workbench_program_drafts (owner_actor_id,workdraft_id)
        WHERE workdraft_id IS NOT NULL AND operation_id IS NULL
    """)
    op.drop_index("ix_program_drafts_recent", table_name="workbench_program_drafts")
    op.execute("""
        CREATE INDEX ix_program_drafts_recent ON workbench_program_drafts
        (owner_actor_id,updated_at DESC,draft_id DESC)
        WHERE operation_id IS NULL AND workdraft_id IS NULL
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_program_drafts IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_drafts WHERE workdraft_id IS NOT NULL)
        THEN RAISE EXCEPTION 'Preserve workshop candidates and adoption receipts';
        END IF;
    END $$""")
    op.drop_index("ix_program_drafts_recent", table_name="workbench_program_drafts")
    op.execute("""
        ALTER TABLE workbench_program_drafts
        DROP COLUMN workdraft_id, DROP COLUMN adoption_basis
    """)
    op.execute("""
        CREATE INDEX ix_program_drafts_recent ON workbench_program_drafts
        (owner_actor_id,updated_at DESC,draft_id DESC) WHERE operation_id IS NULL
    """)
