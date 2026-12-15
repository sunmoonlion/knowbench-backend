"""Index historical events for visibility-aware last activity, without updating sessions."""

from alembic import op

revision = "20261215_0079"
down_revision = "20261215_0078"


def upgrade() -> None:
    op.execute("""
        CREATE INDEX ix_workbench_event_activity
        ON workbench_session_events (session_id, created_at DESC)
    """)


def downgrade() -> None:
    op.drop_index("ix_workbench_event_activity", table_name="workbench_session_events")
