"""Keep the original claim and turn stop evidence across worker restarts."""

from alembic import op

revision = "20261215_0083"
down_revision = "20261215_0082"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE workbench_sandbox_leases
            ADD COLUMN generation uuid NOT NULL DEFAULT gen_random_uuid()
    """)
    op.execute("""
        ALTER TABLE workbench_commands
            ADD COLUMN lease_generation uuid,
            ADD COLUMN dispatch_state text NOT NULL DEFAULT 'check'
                CHECK (dispatch_state IN ('ready','sent','confirmed','cancelled','check')),
            ADD COLUMN dispatched_at timestamptz,
            ADD COLUMN capability_scope text
    """)
    # A legacy pending row may have been reclaimed after a lost response.
    # Only new inserts are known to have never crossed the dispatch boundary.
    op.execute(
        "ALTER TABLE workbench_commands ALTER COLUMN dispatch_state SET DEFAULT 'ready'"
    )
    op.execute("""
        CREATE TABLE workbench_turn_stops (
            owner_actor_id uuid NOT NULL,
            operation_id uuid NOT NULL,
            request_id varchar(128) NOT NULL,
            requested_turn text,
            interrupt_id uuid UNIQUE,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (owner_actor_id,operation_id),
            UNIQUE (owner_actor_id,request_id),
            FOREIGN KEY (owner_actor_id,request_id)
                REFERENCES workbench_turn_requests(owner_actor_id,request_id)
        )
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            LOCK TABLE workbench_turn_stops,workbench_commands,workbench_sandbox_leases IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT FROM workbench_turn_stops)
                OR EXISTS (SELECT FROM workbench_commands WHERE status IN ('pending','claimed')
                    OR lease_generation IS NOT NULL OR dispatched_at IS NOT NULL)
                OR EXISTS (SELECT FROM workbench_sandbox_leases WHERE expires_at>clock_timestamp()) THEN
                RAISE EXCEPTION 'Preserve dispatch and stop evidence';
            END IF;
        END $$
    """)
    op.drop_table("workbench_turn_stops")
    op.execute("""ALTER TABLE workbench_commands DROP COLUMN lease_generation,
        DROP COLUMN dispatch_state, DROP COLUMN dispatched_at, DROP COLUMN capability_scope""")
    op.drop_column("workbench_sandbox_leases", "generation")
