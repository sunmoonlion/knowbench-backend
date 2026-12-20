"""Keep a draft trial distinct from every registered version and its usage."""

from alembic import op

revision = "20261220_0150"
down_revision = "20261220_0149"


def upgrade():
    op.create_check_constraint(
        "ck_program_trial_subject",
        "workbench_tasks",
        """
        pack_source <> 'program-trial' OR (
          jsonb_typeof(pack_snapshot->'source') IS NOT DISTINCT FROM 'object'
          AND NOT (pack_snapshot->'source' ? 'content')
          AND (
            (pack_snapshot->'source' ?& array['source_id','version','digest']
              AND NOT (pack_snapshot->'source' ?| array['draft_id','revision','stamp']))
            OR
            (pack_snapshot->'source' ?& array['draft_id','revision','stamp','digest']
              AND NOT (pack_snapshot->'source' ?| array['source_id','version'])
              AND NOT (pack_snapshot ? 'program_image'))
          )
        )
        """,
    )
    op.execute("""
        CREATE INDEX ix_draft_trial_history ON workbench_tasks
        (owner_actor_id, (pack_snapshot#>>'{source,draft_id}'), (pack_snapshot#>>'{source,revision}'),
         created_at DESC, idempotency_key DESC)
        WHERE pack_source='program-trial' AND pack_snapshot#>>'{source,draft_id}' IS NOT NULL
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM workbench_tasks WHERE pack_source='program-trial'
                     AND pack_snapshot->'source' ? 'draft_id') THEN
            RAISE EXCEPTION 'Preserve draft trial receipts and usage';
          END IF;
        END $$
    """)
    op.drop_index("ix_draft_trial_history", table_name="workbench_tasks")
    op.drop_constraint("ck_program_trial_subject", "workbench_tasks", type_="check")
