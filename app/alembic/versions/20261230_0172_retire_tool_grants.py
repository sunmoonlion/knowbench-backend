"""Retire pre-attempt blanket permissions without reauthorizing historical decisions."""

import sqlalchemy as sa

from alembic import op

revision = "20261230_0172"
down_revision = "20261230_0171"


def upgrade():
    op.execute("LOCK TABLE workbench_tool_grants IN ACCESS EXCLUSIVE MODE")
    if not op.get_bind().scalar(
        sa.text("SELECT EXISTS(SELECT FROM workbench_tool_grants)")
    ):
        op.drop_table("workbench_tool_grants")
        return
    op.rename_table("workbench_tool_grants", "workbench_retired_grant_evidence")
    op.execute(
        "ALTER TABLE workbench_retired_grant_evidence RENAME CONSTRAINT workbench_tool_grants_pkey TO workbench_retired_grant_evidence_pkey"
    )
    op.execute(
        "ALTER INDEX ix_workbench_tool_grants_session RENAME TO ix_retired_grant_evidence_session"
    )
    op.execute("""CREATE FUNCTION keep_retired_decisions() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'Retired decisions are read-only' USING ERRCODE='23514'; END $$""")
    op.execute("""CREATE TRIGGER seal_retired_decisions
        BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON workbench_retired_grant_evidence
        FOR EACH STATEMENT EXECUTE FUNCTION keep_retired_decisions()""")


def downgrade():
    # No old application can accidentally consume approvals scoped to different attempts.
    if op.get_bind().scalar(
        sa.text("SELECT to_regclass('workbench_retired_grant_evidence') IS NOT NULL")
    ):
        raise RuntimeError(
            "Keep retired decisions sealed. Restore from a separately verified snapshot."
        )
    op.execute("""CREATE TABLE workbench_tool_grants(
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(), session_id uuid NOT NULL, task_id uuid,
        category varchar(32) NOT NULL, command_prefix jsonb, granted_by varchar(128) NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now())""")
    op.create_index(
        "ix_workbench_tool_grants_session", "workbench_tool_grants", ["session_id"]
    )
