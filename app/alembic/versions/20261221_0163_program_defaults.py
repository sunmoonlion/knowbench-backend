"""Pin the owner's program defaults separately for new chats and new work."""

from alembic import op

revision = "20261221_0163"
down_revision = "20261221_0162"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_program_defaults (
            owner_actor_id uuid NOT NULL,
            revision bigint NOT NULL CHECK(revision>0),
            operation_id uuid NOT NULL,
            choices jsonb NOT NULL CHECK(
                jsonb_typeof(choices)='object' AND choices ?& array['chat','work'] AND
                jsonb_typeof(choices->'chat')='array' AND jsonb_typeof(choices->'work')='array'
            ),
            saved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (owner_actor_id, revision),
            UNIQUE (owner_actor_id, operation_id)
        )
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_program_defaults IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_defaults) THEN
            RAISE EXCEPTION 'Keep program defaults and their receipts';
        END IF;
    END $$""")
    op.drop_table("workbench_program_defaults")
