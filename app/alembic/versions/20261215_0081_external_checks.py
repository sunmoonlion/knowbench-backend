"""Keep receipt checks separate from dispatch, acceptance and fee records."""

from alembic import op

revision = "20261215_0081"
down_revision = "20261215_0080"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE workbench_external_checks (
            id uuid PRIMARY KEY,
            call_id uuid NOT NULL REFERENCES workbench_calls(id),
            action text NOT NULL CHECK (action IN ('check','cancel')),
            snapshot text NOT NULL,
            status text NOT NULL CHECK (status IN ('checking','unknown','confirmed')),
            remote_id text,
            remote_state text,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (call_id,snapshot),
            CHECK ((status='confirmed')=(remote_id IS NOT NULL AND remote_state IS NOT NULL))
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_external_cancel ON workbench_external_checks (call_id)
        WHERE action='cancel'
    """)
    op.execute("""
        CREATE INDEX ix_external_receipts ON workbench_external_checks (call_id,created_at DESC,id DESC)
    """)
    op.execute("""
        CREATE INDEX ix_external_accounts ON workbench_capability_assets
          (owner_actor_id,updated_at DESC,id DESC)
          WHERE detail#>>'{oauth,protocol}'='a2a'
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
          LOCK TABLE workbench_external_checks IN ACCESS EXCLUSIVE MODE;
          IF EXISTS (SELECT FROM workbench_external_checks) THEN
            RAISE EXCEPTION 'Keep external receipt evidence and the cancellation guard';
          END IF;
        END $$
    """)
    op.execute("DROP INDEX ix_external_accounts")
    op.drop_table("workbench_external_checks")
