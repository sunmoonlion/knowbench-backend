"""File receipts survive cleanup. A source action can never be downloaded twice."""

from alembic import op

revision = "20261221_0156"
down_revision = "20261221_0155"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_program_inbox (
            call_id uuid PRIMARY KEY REFERENCES workbench_calls(id),
            owner_actor_id uuid NOT NULL,
            basis text NOT NULL CHECK(basis ~ '^[a-f0-9]{64}$'),
            target jsonb NOT NULL CHECK(
                jsonb_typeof(target)='object' AND target ? 'call_id'
                AND target->>'call_id'=call_id::text AND target ? 'file'
                AND jsonb_typeof(target->'file')='object'
                AND NOT ((target->'file') ?| array['content','data_base64','bytes_base64'])
            ),
            status text NOT NULL CHECK(status IN
                ('requesting','staged','failed','unknown','expired','revoked','discarded')),
            approved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            checked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            expires_at timestamptz NOT NULL,
            received_at timestamptz,
            cleared_at timestamptz,
            sealed bytea,
            CHECK ((status='staged')=(sealed IS NOT NULL)),
            CHECK (sealed IS NULL OR octet_length(sealed) BETWEEN 1 AND 700000),
            CHECK (status<>'staged' OR received_at IS NOT NULL),
            CHECK ((cleared_at IS NOT NULL)=(status IN ('expired','revoked','discarded')))
        )
    """)
    op.execute("""
        CREATE INDEX program_inbox_cleanup ON workbench_program_inbox(checked_at,call_id)
        WHERE status IN ('requesting','staged')
    """)
    op.execute("""
        CREATE INDEX program_inbox_owner ON workbench_program_inbox(owner_actor_id,expires_at)
        WHERE status='staged'
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_program_inbox IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_inbox)
        THEN RAISE EXCEPTION 'Keep file receipts and unknown downloads';
        END IF;
    END $$""")
    op.drop_table("workbench_program_inbox")
