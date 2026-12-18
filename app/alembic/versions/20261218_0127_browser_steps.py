"""Keep per-action browser evidence independent from the mutable approval response."""

from alembic import op

revision = "20261218_0127"
down_revision = "20261218_0126"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_browser_steps (
            call_id uuid NOT NULL REFERENCES workbench_calls(id),
            generation bigint NOT NULL CHECK(generation>0),
            step int NOT NULL CHECK(step BETWEEN 0 AND 4),
            event text NOT NULL CHECK(event IN (
                'claimed','navigate','request','response','type','submit','verify','verified'
            )),
            proof text CHECK (proof ~ '^[0-9a-f]{64}$'),
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            ordinal bigint GENERATED ALWAYS AS IDENTITY,
            PRIMARY KEY(call_id,generation,step,event)
        )
    """)
    op.execute("""CREATE UNIQUE INDEX browser_action_claim ON workbench_browser_steps(call_id)
        WHERE event='claimed'""")


def downgrade():
    op.execute("LOCK TABLE workbench_browser_steps IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_browser_steps)
        THEN RAISE EXCEPTION 'Keep browser evidence for outstanding and completed actions';
        END IF;
    END $$""")
    op.drop_table("workbench_browser_steps")
