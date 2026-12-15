"""Index native thread lookups without rewriting or adopting legacy duplicates."""

from alembic import op

revision = "20261216_0091"
down_revision = "20261216_0090"


def upgrade() -> None:
    op.execute("""
        CREATE INDEX ix_workbench_sessions_native_thread
            ON workbench_sessions(thread_id) WHERE thread_id IS NOT NULL
    """)


def downgrade() -> None:
    op.drop_index(
        "ix_workbench_sessions_native_thread", table_name="workbench_sessions"
    )
