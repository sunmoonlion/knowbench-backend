"""Defaults affect only future personal conversations. Never infer past permissions."""

from alembic import op

revision = "20261218_0116"
down_revision = "20261218_0115"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_skill_discovery (
          owner_actor_id uuid NOT NULL,
          revision bigint NOT NULL CHECK(revision>0),
          operation_id uuid NOT NULL,
          chat boolean NOT NULL,work boolean NOT NULL,
          changed_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(owner_actor_id,revision),
          UNIQUE(owner_actor_id,operation_id)
        )
    """)


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_skill_discovery)
          OR EXISTS (SELECT FROM workbench_capability_selections WHERE detail ? 'skill_snapshot')
        THEN RAISE EXCEPTION 'Keep saved discovery choices and exact scopes';
        END IF;
    END $$""")
    op.drop_table("workbench_skill_discovery")
