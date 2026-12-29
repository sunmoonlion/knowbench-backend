"""Share bounded MCP occupancy across serving and recovery processes."""

import sqlalchemy as sa

from alembic import op

revision = "20261230_0173"
down_revision = "20261230_0172"


def upgrade() -> None:
    # Only active reservations, never credentials, arguments or historical receipts.
    op.execute("""
        CREATE TABLE workbench_upstream_leases (
            call_id uuid PRIMARY KEY REFERENCES workbench_calls(id) ON DELETE CASCADE,
            owner_actor_id uuid NOT NULL,
            work_id uuid NOT NULL,
            connection_id uuid NOT NULL,
            provider_key text NOT NULL,
            account_key text NOT NULL,
            expires_at timestamptz NOT NULL
        )
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE workbench_upstream_leases IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT FROM workbench_upstream_leases WHERE expires_at>clock_timestamp())"
        )
    ):
        raise RuntimeError("Cannot remove active MCP reservations")
    op.execute("DROP TABLE workbench_upstream_leases")
