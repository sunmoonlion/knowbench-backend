"""Pin MCP repair receipts to the exact request that opened the center."""

from alembic import op

revision = "20261218_0125"
down_revision = "20261218_0124"


def upgrade():
    op.execute("""
        ALTER TABLE workbench_resource_handoffs
        ADD COLUMN need_id uuid REFERENCES workbench_operation_needs(id),
        ADD CONSTRAINT ck_handoff_mcp_need CHECK (
            need_id IS NULL OR (kind='mcp' AND task_id IS NULL AND request_id IS NULL)
        )
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_resource_handoffs IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_resource_handoffs WHERE need_id IS NOT NULL)
        THEN RAISE EXCEPTION 'Retain the original operation repair receipts';
        END IF;
    END $$""")
    op.drop_column("workbench_resource_handoffs", "need_id")
