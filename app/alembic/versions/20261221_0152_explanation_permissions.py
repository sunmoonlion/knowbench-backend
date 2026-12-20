"""An author's one-use permission records an excerpt range, never the source."""

from alembic import op

revision = "20261221_0152"
down_revision = "20261220_0151"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_explanation_permissions (
            owner_actor_id uuid NOT NULL,
            draft_id uuid NOT NULL,
            operation_id uuid NOT NULL,
            revision integer NOT NULL CHECK (revision > 0),
            stamp text NOT NULL CHECK (stamp ~ '^[0-9a-f]{64}$'),
            first_line integer NOT NULL CHECK (first_line > 0),
            last_line integer NOT NULL CHECK (last_line BETWEEN first_line AND 262145),
            offer jsonb NOT NULL CHECK (jsonb_typeof(offer)='object'
                AND offer ? 'basis' AND NOT offer ? 'material'),
            granted_at timestamptz NOT NULL DEFAULT statement_timestamp(),
            expires_at timestamptz NOT NULL CHECK (expires_at > granted_at),
            withdrawn_at timestamptz,
            task_id uuid UNIQUE REFERENCES workbench_tasks(id),
            PRIMARY KEY (owner_actor_id,operation_id),
            FOREIGN KEY (owner_actor_id,draft_id)
                REFERENCES workbench_program_drafts(owner_actor_id,draft_id)
        )
    """)
    op.execute("""
        CREATE INDEX ix_explanation_permission_draft ON workbench_explanation_permissions
        (owner_actor_id,draft_id,revision,granted_at DESC)
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_explanation_permissions IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_explanation_permissions)
        THEN RAISE EXCEPTION 'Keep explanation permissions and request references';
        END IF;
    END $$""")
    op.drop_table("workbench_explanation_permissions")
