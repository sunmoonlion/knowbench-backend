"""Account-scoped operation refresh, durable request aliases and impact notices."""

from alembic import op

revision = "20261218_0119"
down_revision = "20261218_0118"


def upgrade():
    op.execute("""CREATE TABLE workbench_mcp_refreshes (
        discovery_id uuid PRIMARY KEY REFERENCES workbench_mcp_discoveries(id),
        previous_digest text NOT NULL,
        last_checked_at timestamptz,
        publication_revision bigint,
        continuity jsonb NOT NULL,
        held text[] NOT NULL,
        changes jsonb NOT NULL DEFAULT '[]',
        notice_at timestamptz,
        received_at timestamptz,
        CHECK (received_at IS NULL OR notice_at IS NOT NULL)
    )""")
    op.execute("""CREATE TABLE workbench_mcp_refresh_requests (
        owner_actor_id uuid NOT NULL,
        operation_id uuid NOT NULL,
        discovery_id uuid NOT NULL REFERENCES workbench_mcp_refreshes(discovery_id),
        PRIMARY KEY(owner_actor_id,operation_id)
    )""")
    op.execute("""CREATE INDEX mcp_personal_attempt ON workbench_mcp_discoveries
       (owner_actor_id,connection_id,started_at DESC) WHERE scope='personal'""")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM workbench_mcp_refreshes) THEN
        RAISE EXCEPTION 'Preserve personal refresh receipts and operation restrictions';
      END IF;
    END $$""")
    op.execute("DROP INDEX mcp_personal_attempt")
    op.execute("DROP TABLE workbench_mcp_refresh_requests")
    op.execute("DROP TABLE workbench_mcp_refreshes")
