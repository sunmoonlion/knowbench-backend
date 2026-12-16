"""Private usage display preferences, independent of the execution ledger."""

from alembic import op

revision = "20261216_0100"
down_revision = "20261216_0099"


def upgrade() -> None:
    op.execute("""CREATE TABLE workbench_usage_preferences (
        actor_id uuid NOT NULL, record_id uuid NOT NULL, revision bigint NOT NULL CHECK(revision>0),
        operation_id uuid NOT NULL, hidden boolean NOT NULL, decided_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (actor_id,record_id,revision), UNIQUE (actor_id,operation_id)
    )""")
    op.execute("""CREATE INDEX ix_usage_calls ON workbench_calls
        (owner_actor_id,created_at DESC,id DESC) WHERE kind='tool'""")
    op.execute("""CREATE INDEX ix_usage_reads ON workbench_session_events
        (session_id,created_at DESC,id DESC) WHERE event_type='capability/skill_read'""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_usage_preferences) THEN
            RAISE EXCEPTION 'Keep usage preference receipts. Repair forward';
        END IF;
    END $$""")
    op.drop_index("ix_usage_reads", table_name="workbench_session_events")
    op.drop_index("ix_usage_calls", table_name="workbench_calls")
    op.drop_table("workbench_usage_preferences")
