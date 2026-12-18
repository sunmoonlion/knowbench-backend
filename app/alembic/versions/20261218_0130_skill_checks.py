"""Repository checks are advisory and cannot replace the selected asset."""

from alembic import op

revision = "20261218_0130"
down_revision = "20261218_0129"


def actions(values):
    op.drop_constraint(
        "workbench_skill_decisions_action_check", "workbench_skill_decisions"
    )
    op.create_check_constraint(
        "workbench_skill_decisions_action_check",
        "workbench_skill_decisions",
        f"action IN ({values})",
    )


def upgrade():
    op.execute("""
       ALTER TABLE workbench_skill_installations
         ADD COLUMN tracking boolean NOT NULL DEFAULT false,
         ADD COLUMN due_at timestamptz,
         ADD COLUMN checking uuid,
         ADD COLUMN checked_at timestamptz,
         ADD COLUMN check_issue text CHECK(check_issue IN ('unavailable','missing','invalid')),
         ADD COLUMN last_success timestamptz,
         ADD COLUMN observed_commit text,
         ADD COLUMN observed_digest text,
         ADD CHECK (NOT tracking OR (source_url IS NOT NULL AND due_at IS NOT NULL)),
         ADD CHECK (checking IS NULL OR tracking)
    """)
    op.execute("""CREATE INDEX ix_skill_check_due ON workbench_skill_installations(due_at,id)
                  WHERE tracking""")
    op.execute("""CREATE INDEX ix_skill_check_origin ON workbench_skill_installations(source_url)
                  WHERE tracking""")
    actions("'switch','enable','disable','remove','follow','unfollow'")


def downgrade():
    op.execute(
        "LOCK TABLE workbench_skill_installations,workbench_skill_decisions IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_skill_installations WHERE tracking OR checked_at IS NOT NULL)
           OR EXISTS (SELECT FROM workbench_skill_decisions WHERE action IN ('follow','unfollow'))
        THEN RAISE EXCEPTION 'Preserve repository check history';
        END IF;
    END $$""")
    actions("'switch','enable','disable','remove'")
    op.execute("""
       ALTER TABLE workbench_skill_installations
         DROP COLUMN tracking, DROP COLUMN due_at, DROP COLUMN checking, DROP COLUMN checked_at,
         DROP COLUMN check_issue,DROP COLUMN last_success,DROP COLUMN observed_commit,DROP COLUMN observed_digest
    """)
