"""Pause periodic work without a confirmed matching cap. Never infer consent."""

import sqlalchemy as sa

from alembic import op

revision = "20261218_0113"
down_revision = "20261218_0112"


def upgrade():
    op.execute("""
        UPDATE workbench_expert_duties
        SET config=jsonb_set(config, '{match_budget}', 'null'::jsonb), paused=true
        WHERE config->>'match_budget' IS NULL
    """)
    op.execute(r"""
        ALTER TABLE workbench_expert_duties ADD CONSTRAINT duty_matching_cap CHECK (
            (CASE
                WHEN config->'match_budget' = 'null'::jsonb THEN paused
                WHEN jsonb_typeof(config->'match_budget')='object'
                    AND jsonb_typeof(config#>'{match_budget,limit}')='string'
                    AND config#>>'{match_budget,limit}' ~ '^(0|[1-9][0-9]{0,2})(\.[0-9]{1,6})?$'
                THEN config#>>'{match_budget,currency}'='CNY'
                    AND (config#>>'{match_budget,limit}')::numeric > 0
                    AND (config#>>'{match_budget,limit}')::numeric <= 100
                ELSE false
            END) IS TRUE
        )
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_expert_duties IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS(SELECT FROM workbench_expert_duties)")
    ):
        raise RuntimeError("Retain periodic budgets and pending decisions")
    op.execute("ALTER TABLE workbench_expert_duties DROP CONSTRAINT duty_matching_cap")
