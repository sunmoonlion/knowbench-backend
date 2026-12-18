"""Pin connection impact checks and keep each owner's original change receipts."""

from alembic import op

revision = "20261218_0120"
down_revision = "20261218_0119"


def upgrade():
    op.execute("""
      CREATE TABLE workbench_mcp_connection_changes(
        owner_actor_id uuid NOT NULL,
        operation_id uuid NOT NULL,
        connection_id uuid NOT NULL REFERENCES workbench_capability_assets(id),
        request_digest text NOT NULL,
        action text NOT NULL CHECK(action IN ('pause','resume','disconnect')),
        revision bigint NOT NULL CHECK(revision>0),
        impact jsonb NOT NULL,
        status text NOT NULL CHECK(status IN
          ('checking','active','disabled','disconnected','reauth_required','stale','incomplete')),
        external text NOT NULL CHECK(external IN ('none','self','unconfirmed','revoked')),
        discovery_id uuid REFERENCES workbench_mcp_refreshes(discovery_id),
        publication_revision bigint,
        started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        finished_at timestamptz,
        PRIMARY KEY(owner_actor_id,operation_id),
        CHECK((action='resume')=(discovery_id IS NOT NULL)),
        CHECK((status='checking')=(finished_at IS NULL)),
        CHECK(action='disconnect' OR external='none')
      )
    """)
    op.execute("""CREATE INDEX connection_change_history
        ON workbench_mcp_connection_changes(owner_actor_id,connection_id,started_at DESC)""")


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM workbench_mcp_connection_changes) THEN
          RAISE EXCEPTION 'Retain connection changes and revocation receipts';
        END IF;
    END $$""")
    op.execute("DROP TABLE workbench_mcp_connection_changes")
