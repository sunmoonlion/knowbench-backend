"""Index past and future commission receipts without rewriting task or fee history."""

from alembic import op

revision = "20261215_0080"
down_revision = "20261215_0079"


def upgrade() -> None:
    op.execute("""
        CREATE INDEX ix_workbench_task_receipts ON workbench_session_events (task_id, cursor)
        WHERE task_id IS NOT NULL
    """)
    op.execute("""
        CREATE INDEX ix_workbench_task_pending ON workbench_interactions (task_id, expires_at, created_at, id)
        WHERE status='pending'
    """)


def downgrade() -> None:
    op.drop_index("ix_workbench_task_pending", table_name="workbench_interactions")
    op.drop_index("ix_workbench_task_receipts", table_name="workbench_session_events")
