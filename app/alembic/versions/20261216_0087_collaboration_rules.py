"""Append-only personal collaboration rules, distinct from each work agreement."""

from alembic import op

revision = "20261216_0087"
down_revision = "20261216_0086"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE workbench_collaboration_rules (
            owner_id uuid NOT NULL REFERENCES auth_user(id),
            revision bigint NOT NULL CHECK (revision > 0),
            operation_id uuid NOT NULL,
            mode text NOT NULL CHECK (mode IN ('on_demand','single')),
            allow_requests boolean NOT NULL,
            limits_version integer NOT NULL CHECK (limits_version > 0),
            saved_at timestamptz NOT NULL DEFAULT statement_timestamp(),
            PRIMARY KEY (owner_id, revision),
            UNIQUE (owner_id, operation_id),
            CHECK (mode='on_demand' OR NOT allow_requests)
        )
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE workbench_collaboration_rules IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM workbench_collaboration_rules) THEN
                RAISE EXCEPTION 'Keep saved collaboration rules and receipts';
            END IF;
        END $$
    """)
    op.drop_table("workbench_collaboration_rules")
