"""Preserve the author’s starting revision independently of a later comparison."""

from alembic import op

revision = "20261221_0160"
down_revision = "20261221_0159"


def upgrade():
    op.execute("""
        ALTER TABLE workbench_program_drafts
          DROP CONSTRAINT workbench_program_drafts_check2,
          ADD COLUMN compared_version integer,
          ADD COLUMN compared_removed boolean,
          ADD CONSTRAINT draft_comparison_target
            FOREIGN KEY (owner_actor_id,origin_id,compared_version)
            REFERENCES workbench_registry_sources(owner_actor_id,source_id,version),
          ADD CONSTRAINT draft_comparison CHECK (
            (compared_version IS NULL)=(compared_removed IS NULL)
            AND (compared_version IS NULL OR
                (origin_version IS NOT NULL AND compared_version>origin_version))),
          ADD CONSTRAINT draft_append CHECK (
            (saved_id IS NULL)=(saved_version IS NULL)
            AND (saved_id IS NULL OR (operation_id IS NOT NULL
              AND saved_version=coalesce(compared_version,origin_version,0)+1
              AND (origin_id IS NULL OR saved_id=origin_id))))
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_program_drafts IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_drafts WHERE compared_version IS NOT NULL) THEN
            RAISE EXCEPTION 'Keep the reviewed program versions and original draft sources';
        END IF;
    END $$""")
    op.execute("""
        ALTER TABLE workbench_program_drafts
          DROP CONSTRAINT draft_append,
          DROP CONSTRAINT draft_comparison,
          DROP CONSTRAINT draft_comparison_target,
          DROP COLUMN compared_version,
          DROP COLUMN compared_removed,
          ADD CONSTRAINT workbench_program_drafts_check2 CHECK (
            (saved_id IS NULL)=(saved_version IS NULL)
            AND (saved_id IS NULL OR (operation_id IS NOT NULL
              AND saved_version=coalesce(origin_version,0)+1
              AND (origin_id IS NULL OR saved_id=origin_id))))
    """)
