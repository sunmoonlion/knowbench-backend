"""Keep exact operation evidence and independent, revocable mode decisions."""

from alembic import op

revision = "20261230_0169"
down_revision = "20261230_0168"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_mcp_operation_rules (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            service_id uuid NOT NULL, environment text NOT NULL, revision bigint NOT NULL,
            config_digest varchar(64) NOT NULL, native_name text NOT NULL,
            rule_digest varchar(64) NOT NULL UNIQUE,
            evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence)='object'),
            filed_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )""")
    op.execute("""CREATE INDEX mcp_rules_current ON workbench_mcp_operation_rules
        (service_id,environment,revision,config_digest,native_name,id DESC)""")
    op.execute("""
        CREATE TABLE workbench_mcp_review_receipts (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            actor_id uuid NOT NULL, operation_id uuid NOT NULL,
            service_id uuid NOT NULL, attempt uuid NOT NULL REFERENCES workbench_mcp_discoveries(id),
            request_digest varchar(64) NOT NULL, listing_digest varchar(64) NOT NULL,
            independence_check uuid NOT NULL, staff_policy text NOT NULL,
            decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE(actor_id,operation_id)
        )""")
    op.execute("""
        CREATE TABLE workbench_mcp_operation_decisions (
            rule_id bigint NOT NULL REFERENCES workbench_mcp_operation_rules(id),
            receipt_id bigint NOT NULL REFERENCES workbench_mcp_review_receipts(id),
            agent boolean NOT NULL, direct boolean NOT NULL,
            PRIMARY KEY(rule_id,receipt_id)
        )""")
    op.execute(
        "CREATE INDEX mcp_review_items ON workbench_mcp_operation_decisions(receipt_id)"
    )

    op.execute(
        "CREATE INDEX mcp_recent_reviews ON workbench_mcp_review_receipts(actor_id,id DESC)"
    )


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_mcp_operation_rules) OR
            EXISTS (SELECT FROM workbench_mcp_review_receipts) THEN
            RAISE EXCEPTION 'Retain MCP review evidence and original receipts';
        END IF;
    END $$""")
    for table in ("operation_decisions", "review_receipts", "operation_rules"):
        op.drop_table("workbench_mcp_" + table)
