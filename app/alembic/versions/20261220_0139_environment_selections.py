"""A new immutable program revision pins one verified environment."""

from alembic import op

revision = "20261220_0139"
down_revision = "20261220_0138"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_program_environment_selections (
            owner_actor_id uuid NOT NULL,
            source_id uuid NOT NULL,
            version integer NOT NULL CHECK (version>1),
            operation_id uuid NOT NULL,
            command_digest text NOT NULL CHECK (command_digest ~ '^[a-f0-9]{64}$'),
            request_id uuid NOT NULL UNIQUE,
            request_revision integer NOT NULL,
            fingerprint text NOT NULL CHECK (fingerprint ~ '^[a-f0-9]{64}$'),
            access_digest text NOT NULL CHECK (access_digest ~ '^[a-f0-9]{64}$'),
            selected_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(owner_actor_id,source_id,version),
            UNIQUE(owner_actor_id,operation_id),
            FOREIGN KEY(owner_actor_id,source_id,version)
                REFERENCES workbench_registry_sources(owner_actor_id,source_id,version),
            FOREIGN KEY(request_id,request_revision)
                REFERENCES workbench_environment_decisions(request_id,revision)
        )
    """)
    op.execute("""
        CREATE INDEX ix_program_selections_fingerprint
        ON workbench_program_environment_selections(fingerprint)
    """)
    op.execute("""
        CREATE TRIGGER workbench_keep_environment_selection
        BEFORE UPDATE OR DELETE ON workbench_program_environment_selections
        FOR EACH ROW EXECUTE FUNCTION workbench_keep_program_contract()
    """)


def downgrade():
    op.execute("""
        LOCK TABLE workbench_program_environment_selections IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_environment_selections)
        THEN RAISE EXCEPTION 'Keep program environment selection receipts';
        END IF;
    END $$""")
    op.drop_table("workbench_program_environment_selections")
