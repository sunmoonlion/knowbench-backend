"""Append-only display text scoped to one exact public or account definition."""

from alembic import op

revision = "20261219_0132"
down_revision = "20261219_0131"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_mcp_labels (
            service_id uuid NOT NULL,
            environment text NOT NULL,
            native_name text NOT NULL,
            descriptor_digest text NOT NULL,
            connection_id uuid REFERENCES workbench_capability_assets(id),
            connection_revision bigint,
            revision bigint NOT NULL CHECK (revision > 0),
            source text NOT NULL CHECK (source IN ('reviewer','owner','model')),
            title text NOT NULL CHECK (length(title) BETWEEN 1 AND 100),
            purpose text NOT NULL CHECK (length(purpose) <= 280),
            category text NOT NULL CHECK (length(category) <= 80),
            editor uuid NOT NULL,
            operation_id uuid NOT NULL,
            request_digest text NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (editor, operation_id),
            FOREIGN KEY (service_id,environment,native_name,descriptor_digest)
                REFERENCES workbench_mcp_contracts(service_id,environment,native_name,descriptor_digest),
            UNIQUE NULLS NOT DISTINCT (service_id,environment,native_name,descriptor_digest,connection_id,revision),
            CHECK ((connection_id IS NULL) = (connection_revision IS NULL)),
            CHECK (source='model' OR (source='reviewer')=(connection_id IS NULL))
        )
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
            LOCK TABLE workbench_mcp_labels IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM workbench_mcp_labels) THEN
                RAISE EXCEPTION 'Keep original MCP label corrections';
            END IF;
        END $$
    """)
    op.execute("DROP TABLE workbench_mcp_labels")
