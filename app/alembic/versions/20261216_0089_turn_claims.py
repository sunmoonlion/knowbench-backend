"""Preserve each original turn command claim before the queue can release it."""

from alembic import op

revision = "20261216_0089"
down_revision = "20261216_0088"


def upgrade() -> None:
    # Older requests can already have lost their first claims. Never infer a count.
    op.execute("""
        ALTER TABLE workbench_turn_requests ADD COLUMN tracks_claims boolean NOT NULL DEFAULT false
    """)
    op.execute(
        "ALTER TABLE workbench_turn_requests ALTER COLUMN tracks_claims SET DEFAULT true"
    )
    op.execute("""
        CREATE TABLE workbench_turn_claims (
            command_id uuid NOT NULL REFERENCES workbench_turn_requests(command_id),
            ordinal bigint NOT NULL CHECK (ordinal > 0),
            owner_actor_id uuid NOT NULL,
            request_id varchar(128) NOT NULL,
            session_id uuid NOT NULL,
            sandbox_id uuid NOT NULL,
            agent_target text NOT NULL,
            generation uuid NOT NULL,
            claimed_at timestamptz NOT NULL,
            dispatch_started_at timestamptz,
            outcome text CHECK (outcome IN ('requeued','confirmed','check','cancelled')),
            closed_at timestamptz,
            CHECK ((outcome IS NULL)=(closed_at IS NULL)),
            PRIMARY KEY (command_id,ordinal)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX open_turn_claim ON workbench_turn_claims(command_id)
            WHERE closed_at IS NULL
    """)
    # All state transitions already serialize on the same command row. Capture
    # them in that transaction, including stop, lost lease and late host ACK.
    op.execute("""
        CREATE FUNCTION record_turn_claim() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.status='pending' AND NEW.status='claimed'
               AND NEW.dispatch_state='ready' AND NEW.lease_generation IS NOT NULL
               AND NEW.claimed_at IS NOT NULL THEN
                INSERT INTO workbench_turn_claims
                    (command_id,ordinal,owner_actor_id,request_id,session_id,
                     sandbox_id,agent_target,generation,claimed_at)
                SELECT NEW.id,coalesce((SELECT max(ordinal) FROM workbench_turn_claims
                        WHERE command_id=NEW.id),0)+1,
                    r.owner_actor_id,r.request_id,r.session_id,NEW.sandbox_id,
                    NEW.agent_target,NEW.lease_generation,NEW.claimed_at
                FROM workbench_turn_requests r
                WHERE r.command_id=NEW.id AND r.session_id=NEW.session_id
                    AND r.request_id=NEW.payload->>'request_id';
            ELSIF OLD.status='claimed' THEN
                UPDATE workbench_turn_claims SET
                    dispatch_started_at=coalesce(dispatch_started_at, NEW.dispatched_at),
                    outcome=CASE WHEN NEW.status='pending' AND NEW.dispatch_state='ready'
                                        AND NEW.dispatched_at IS NULL THEN 'requeued'
                                 WHEN NEW.status='claimed' THEN NULL
                                 WHEN NEW.dispatch_state IN ('confirmed','cancelled') THEN NEW.dispatch_state
                                 ELSE 'check' END,
                    closed_at=CASE WHEN NEW.status<>'claimed' THEN clock_timestamp() END
                WHERE command_id=OLD.id AND generation=OLD.lease_generation
                  AND claimed_at=OLD.claimed_at AND closed_at IS NULL;
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER turn_claim_history AFTER UPDATE OF status,dispatch_state ON workbench_commands
        FOR EACH ROW WHEN (OLD.kind='turn.start' AND NEW.kind='turn.start'
            AND (OLD.status IS DISTINCT FROM NEW.status OR OLD.dispatch_state IS DISTINCT FROM NEW.dispatch_state))
        EXECUTE FUNCTION record_turn_claim()
    """)


def downgrade() -> None:
    op.execute(
        "LOCK TABLE workbench_commands,workbench_turn_requests,workbench_turn_claims IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM workbench_turn_claims) THEN
                RAISE EXCEPTION 'Keep the original command claim history';
            END IF;
        END $$
    """)
    op.execute("DROP TRIGGER turn_claim_history ON workbench_commands")
    op.execute("DROP FUNCTION record_turn_claim()")
    op.drop_table("workbench_turn_claims")
    op.drop_column("workbench_turn_requests", "tracks_claims")
