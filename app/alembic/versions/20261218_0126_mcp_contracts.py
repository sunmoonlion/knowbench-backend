"""Keep one immutable MCP contract per service and definition across observations."""

from alembic import op

revision = "20261218_0126"
down_revision = "20261218_0125"


def upgrade():
    op.execute("""
        ALTER TABLE workbench_mcp_discoveries
        ADD CONSTRAINT uq_mcp_discovery_service UNIQUE(id, service_id, environment)
    """)
    op.execute("""
        CREATE TABLE workbench_mcp_contracts (
            service_id uuid NOT NULL, environment text NOT NULL, native_name text NOT NULL,
            descriptor_digest text NOT NULL, descriptor jsonb NOT NULL,
            PRIMARY KEY(service_id, environment, native_name, descriptor_digest),
            CHECK (descriptor ? 'name' AND descriptor->>'name' = native_name)
        )
    """)
    op.execute("""
        ALTER TABLE workbench_mcp_definitions ADD COLUMN service_id uuid, ADD COLUMN environment text
    """)
    op.execute("""
        UPDATE workbench_mcp_definitions f SET service_id=d.service_id, environment=d.environment
        FROM workbench_mcp_discoveries d WHERE d.id=f.discovery_id
    """)
    # Conflicting payloads under one digest must abort the migration.
    op.execute("""
        INSERT INTO workbench_mcp_contracts
        SELECT DISTINCT service_id, environment, native_name, descriptor_digest, descriptor
        FROM workbench_mcp_definitions
    """)
    op.execute("""
        ALTER TABLE workbench_mcp_definitions
        ALTER COLUMN service_id SET NOT NULL, ALTER COLUMN environment SET NOT NULL,
        ADD CONSTRAINT fk_mcp_observation_service FOREIGN KEY(discovery_id, service_id, environment)
            REFERENCES workbench_mcp_discoveries(id, service_id, environment),
        ADD CONSTRAINT fk_mcp_observation_contract FOREIGN KEY(service_id, environment, native_name, descriptor_digest)
            REFERENCES workbench_mcp_contracts(service_id, environment, native_name, descriptor_digest),
        DROP COLUMN descriptor
    """)


def downgrade():
    op.execute("ALTER TABLE workbench_mcp_definitions ADD COLUMN descriptor jsonb")
    op.execute("""
        UPDATE workbench_mcp_definitions f SET descriptor=c.descriptor
        FROM workbench_mcp_contracts c
        WHERE (f.service_id,f.environment,f.native_name,f.descriptor_digest)
            = (c.service_id,c.environment,c.native_name,c.descriptor_digest)
    """)
    op.execute("""
        ALTER TABLE workbench_mcp_definitions
        ALTER COLUMN descriptor SET NOT NULL, DROP COLUMN service_id, DROP COLUMN environment
    """)
    op.execute("DROP TABLE workbench_mcp_contracts")
    op.execute(
        "ALTER TABLE workbench_mcp_discoveries DROP CONSTRAINT uq_mcp_discovery_service"
    )
