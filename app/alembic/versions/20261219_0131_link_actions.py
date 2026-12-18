"""One durable Link dispatch per business call, with separate owner controls."""

from alembic import op

revision = "20261219_0131"
down_revision = "20261218_0130"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_link_actions (
            call_id uuid PRIMARY KEY REFERENCES workbench_calls(id),
            request jsonb NOT NULL,
            receipt jsonb,
            permitted text[] NOT NULL DEFAULT '{}',
            control text NOT NULL DEFAULT 'run' CHECK (control IN ('run','pause','stop')),
            control_revision bigint NOT NULL DEFAULT 0 CHECK (control_revision >= 0),
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CHECK ((request->>'action_id')::uuid=call_id AND request->>'generation'='1'),
            CHECK (receipt IS NULL OR (
                receipt->>'task_digest'=request->>'task_digest'
                AND receipt->>'challenge' IS NULL
                AND (receipt->>'action_id')::uuid=call_id
            ))
        )
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_link_actions IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_link_actions)
        THEN RAISE EXCEPTION 'Preserve dispatched Link requests and their receipts';
        END IF;
    END $$""")
    op.drop_table("workbench_link_actions")
