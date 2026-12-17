"""Keep original quoted units for pinned plans and trials without touching earlier usage."""

import sqlalchemy as sa

from alembic import op

revision = "20261218_0109"
down_revision = "20261218_0108"


def upgrade():
    op.execute("""
    CREATE TABLE workbench_instruction_rates (
        owner_actor_id uuid NOT NULL,
        policy text NOT NULL CHECK (policy ~ '^[0-9a-f]{64}$'),
        tariff jsonb NOT NULL CHECK (jsonb_typeof(tariff)='object'
            AND tariff ?& array['provider','model','currency','as_of','rates']),
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY(owner_actor_id, policy)
    )
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_instruction_rates IN ACCESS EXCLUSIVE MODE")
    if (
        op.get_bind()
        .execute(sa.text("SELECT EXISTS (SELECT FROM workbench_instruction_rates)"))
        .scalar_one()
    ):
        raise RuntimeError("Preserve the original model rates for accepted work")
    op.drop_table("workbench_instruction_rates")
