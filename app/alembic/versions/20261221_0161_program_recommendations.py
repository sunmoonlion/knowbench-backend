"""Keep recommendation history separate from executable program revisions."""

from alembic import op

revision = "20261221_0161"
down_revision = "20261221_0160"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_program_recommendations (
            owner_actor_id uuid NOT NULL,
            operation_id uuid NOT NULL,
            source_id uuid NOT NULL,
            version integer NOT NULL,
            digest text NOT NULL CHECK (digest ~ '^sha256:[0-9a-f]{64}$'),
            recommend boolean NOT NULL,
            basis text NOT NULL CHECK (basis ~ '^[0-9a-f]{64}$'),
            generation bigint NOT NULL CHECK (generation > 0),
            decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (owner_actor_id, operation_id),
            UNIQUE (owner_actor_id, source_id, generation),
            FOREIGN KEY (owner_actor_id, source_id, version)
                REFERENCES workbench_registry_sources(owner_actor_id, source_id, version)
        )
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_program_recommendations IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_recommendations) THEN
            RAISE EXCEPTION 'Keep program recommendation decisions and receipts';
        END IF;
    END $$""")
    op.drop_table("workbench_program_recommendations")
