"""Expiring, non-authorizing locators for a specific commission resource."""

from alembic import op

revision = "20261216_0101"
down_revision = "20261216_0100"


def upgrade() -> None:
    op.execute("""CREATE TABLE workbench_resource_returns(
        reference uuid PRIMARY KEY DEFAULT gen_random_uuid(),actor_id uuid NOT NULL,
        project_id uuid NOT NULL,session_id uuid NOT NULL,commission_id uuid NOT NULL,
        task_id uuid NOT NULL, basis text NOT NULL CHECK (basis IN ('usage','decision','formal','read')),
        target_id uuid NOT NULL,attempt_id uuid, evidence_digest text NOT NULL,
        expires_at timestamptz NOT NULL DEFAULT (statement_timestamp()+interval '10 minutes')
    )""")
    op.execute(
        "CREATE INDEX ix_resource_return_expiry ON workbench_resource_returns (expires_at)"
    )


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        LOCK TABLE workbench_resource_returns IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT FROM workbench_resource_returns WHERE expires_at>clock_timestamp()) THEN
            RAISE EXCEPTION 'Keep active resource return references';
        END IF;
    END $$""")
    op.drop_table("workbench_resource_returns")
