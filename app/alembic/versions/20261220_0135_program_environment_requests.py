"""Bind environment preparation requests to immutable program revisions."""

from alembic import op

revision = "20261220_0135"
down_revision = "20261220_0134"


def upgrade():
    # The digest covers source bytes. A revision must also keep the original
    # contract after approval, including when the author withdraws the source.
    op.execute("""
        CREATE FUNCTION workbench_keep_program_contract() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Register a new revision to change the program contract'
                USING ERRCODE = '23514';
        END $$
    """)
    op.execute("""
        CREATE TRIGGER workbench_keep_program_contract
        BEFORE UPDATE OF program_contract ON workbench_registry_sources
        FOR EACH ROW WHEN (OLD.program_contract IS DISTINCT FROM NEW.program_contract)
        EXECUTE FUNCTION workbench_keep_program_contract()
    """)
    op.execute("""
        CREATE TABLE workbench_program_environment_requests (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            owner_actor_id uuid NOT NULL,
            source_id uuid NOT NULL,
            source_version integer NOT NULL CHECK (source_version > 0),
            source_digest text NOT NULL CHECK (source_digest ~ '^sha256:[a-f0-9]{64}$'),
            environment jsonb NOT NULL CHECK (jsonb_typeof(environment) = 'object'),
            state text NOT NULL DEFAULT 'pending'
                CHECK (state IN ('pending','preparing','verification','ready',
                                 'unavailable','disabled','stopped')),
            public_reason text CHECK (public_reason IS NULL OR length(public_reason) <= 1000),
            revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
            submitted_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (owner_actor_id, source_id, source_version)
                REFERENCES workbench_registry_sources(owner_actor_id, source_id, version),
            UNIQUE (owner_actor_id, source_id, source_version, source_digest)
        )
    """)
    op.execute("""
        CREATE INDEX ix_program_environment_requests_queue
        ON workbench_program_environment_requests(state, submitted_at, id)
    """)
    op.execute("""
        CREATE TABLE workbench_program_environment_request_operations (
            owner_actor_id uuid NOT NULL,
            operation_id uuid NOT NULL,
            request_id uuid NOT NULL REFERENCES workbench_program_environment_requests(id),
            request_digest text NOT NULL CHECK (request_digest ~ '^[a-f0-9]{64}$'),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (owner_actor_id, operation_id)
        )
    """)


def downgrade():
    op.execute(
        "LOCK TABLE workbench_program_environment_requests IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_environment_request_operations)
        THEN RAISE EXCEPTION 'Keep environment request idempotency receipts';
        END IF;
        IF EXISTS (SELECT FROM workbench_program_environment_requests)
        THEN RAISE EXCEPTION 'Keep program environment requests';
        END IF;
    END $$""")
    op.drop_table("workbench_program_environment_request_operations")
    op.drop_index(
        "ix_program_environment_requests_queue",
        table_name="workbench_program_environment_requests",
    )
    op.drop_table("workbench_program_environment_requests")
    op.execute(
        "DROP TRIGGER workbench_keep_program_contract ON workbench_registry_sources"
    )
    op.execute("DROP FUNCTION workbench_keep_program_contract()")
