"""Separate plan revisions from leases, retries and current-window decisions."""

import sqlalchemy as sa

from alembic import op

revision = "20261231_0176"
down_revision = "20261230_0175"


def upgrade() -> None:
    op.add_column(
        "workbench_expert_duties",
        sa.Column(
            "config_revision", sa.BigInteger(), nullable=False, server_default="1"
        ),
    )
    op.drop_index("workbench_expert_duties_due", table_name="workbench_expert_duties")
    op.create_index(
        "workbench_expert_duties_due",
        "workbench_expert_duties",
        ["next_at", "origin"],
        postgresql_where=sa.text("NOT paused"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE workbench_expert_duties IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text("""SELECT EXISTS (
        SELECT FROM workbench_expert_duties
        WHERE config_revision<>1 OR config ? 'value_slot' OR config->'output'='null'::jsonb
        OR approved IS NOT NULL AND NOT (approved ? 'material'))""")
    ):
        raise RuntimeError("Keep the confirmed duty configuration and release history")
    op.drop_index("workbench_expert_duties_due", table_name="workbench_expert_duties")
    op.create_index(
        "workbench_expert_duties_due",
        "workbench_expert_duties",
        ["next_at"],
        postgresql_where=sa.text("NOT paused AND approved IS NOT NULL"),
    )
    op.drop_column("workbench_expert_duties", "config_revision")
