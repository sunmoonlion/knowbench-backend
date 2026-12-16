"""Index only recoverable business approvals. Existing dispatches stay untouched."""

from alembic import op

revision = "20261216_0093"
down_revision = "20261216_0092"


def upgrade() -> None:
    op.execute("""CREATE INDEX ix_calls_pending_dispatch ON workbench_calls(updated_at,id)
        WHERE status='pending_dispatch' AND kind='tool' AND origin='managed'""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM workbench_calls WHERE status IN ('pending_dispatch','not_dispatched')) THEN
            RAISE EXCEPTION 'Retain approved action history and repair forward';
        END IF;
    END $$""")
    op.drop_index("ix_calls_pending_dispatch", table_name="workbench_calls")
