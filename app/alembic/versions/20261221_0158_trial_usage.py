"""Read retained KnowLab meters by their original owner and task."""

from alembic import op

revision = "20261221_0158"
down_revision = "20261221_0157"


def upgrade():
    op.execute("""CREATE INDEX workbench_trial_usage_task
        ON workbench_usage_outbox(owner, (fact->>'task'))
        WHERE fact->>'source'='knowlab'""")


def downgrade():
    op.execute("DROP INDEX workbench_trial_usage_task")
