"""Bind a person's submission before a first session exists. Never infer old dispatch."""

from alembic import op

revision = "20261215_0082"
down_revision = "20261215_0081"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE workbench_turn_requests (
            owner_actor_id uuid NOT NULL,
            request_id varchar(128) NOT NULL,
            request_digest text NOT NULL,
            entry text NOT NULL CHECK (entry IN ('first','followup')),
            session_id uuid NOT NULL REFERENCES workbench_sessions(id),
            session_revision bigint NOT NULL,
            kind text NOT NULL,
            project_id uuid,
            cursor bigint NOT NULL,
            command_id uuid NOT NULL UNIQUE,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY(owner_actor_id,request_id),
            UNIQUE(session_id,cursor)
        )
    """)
    op.execute("""
        CREATE INDEX ix_turn_request_history ON workbench_session_events
        ((payload->>'request_id'),session_id) WHERE event_type IN ('turn/requested','turn/accepted')
    """)
    op.execute("""
        CREATE INDEX ix_user_turn_command_history ON workbench_commands
        ((payload->>'request_id'),session_id) WHERE kind='turn.start'
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            LOCK TABLE workbench_turn_requests IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT FROM workbench_turn_requests) THEN
                RAISE EXCEPTION 'Retain turn receipts for idempotent recovery';
            END IF;
        END $$
    """)
    op.execute("DROP INDEX ix_user_turn_command_history")
    op.execute("DROP INDEX ix_turn_request_history")
    op.drop_table("workbench_turn_requests")
