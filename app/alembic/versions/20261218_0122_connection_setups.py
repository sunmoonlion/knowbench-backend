"""Reserve a personal connection operation before contacting any endpoint."""

from alembic import op

revision = "20261218_0122"
down_revision = "20261218_0121"


def upgrade():
    op.execute("""CREATE TABLE workbench_mcp_setups (
        owner_actor_id uuid NOT NULL, operation_id uuid NOT NULL,
        request_digest text NOT NULL, service_id uuid NOT NULL, service_revision bigint NOT NULL CHECK(service_revision>0),
        service_name text NOT NULL, connection_name text NOT NULL,
        auth text NOT NULL CHECK(auth IN ('bearer','none')),
        target_id uuid, target_revision bigint, expected_subject text,
        handoff_id uuid REFERENCES workbench_resource_handoffs(reference),
        started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        finished_at timestamptz, status text NOT NULL DEFAULT 'checking'
            CHECK(status IN ('checking','discovering','connected','incomplete','rejected','different_account','changed','unavailable')),
        connection_id uuid, revision bigint, discovery_id uuid REFERENCES workbench_mcp_refreshes(discovery_id),
        PRIMARY KEY(owner_actor_id,operation_id),
        CHECK((target_id IS NULL)=(target_revision IS NULL) AND (target_id IS NULL)=(expected_subject IS NULL)),
        CHECK(target_id IS NULL OR auth='bearer' AND target_revision>0 AND (connection_id IS NULL OR connection_id=target_id)),
        CHECK((finished_at IS NULL)=(status IN ('checking','discovering'))),
        CHECK((connection_id IS NULL)=(revision IS NULL)),
        CHECK(status NOT IN ('connected','incomplete','discovering') OR connection_id IS NOT NULL),
        CHECK(status NOT IN ('incomplete','discovering') OR discovery_id IS NOT NULL)
    )""")
    op.execute("""CREATE UNIQUE INDEX mcp_one_setup_per_target ON workbench_mcp_setups(owner_actor_id,target_id)
        WHERE status IN ('checking','discovering') AND target_id IS NOT NULL""")
    op.execute("""CREATE UNIQUE INDEX mcp_one_setup_per_origin ON workbench_mcp_setups(owner_actor_id,handoff_id)
        WHERE status IN ('checking','discovering') AND handoff_id IS NOT NULL""")
    op.execute(
        """CREATE INDEX mcp_account_setups ON workbench_mcp_setups(owner_actor_id,started_at DESC,operation_id DESC)"""
    )


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_mcp_setups) THEN
            RAISE EXCEPTION 'Preserve personal account setup results and unfinished checks';
        END IF;
    END $$""")
    op.execute("DROP TABLE workbench_mcp_setups")
