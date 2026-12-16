"""Bind decisions to a commission, never to the conversation's current selection."""

from alembic import op

revision = "20261216_0097"
down_revision = "20261216_0096"


def upgrade() -> None:
    op.execute("""CREATE TABLE workbench_task_resource_decisions (
        operation_id uuid PRIMARY KEY,
        task_id uuid NOT NULL REFERENCES workbench_tasks(id),
        actor_id uuid NOT NULL,
        revision bigint NOT NULL CHECK(revision>0),
        request_digest varchar(64) NOT NULL,
        receipt jsonb NOT NULL CHECK(jsonb_typeof(receipt)='object'),
        bindings jsonb NOT NULL CHECK(jsonb_typeof(bindings)='object'),
        decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        UNIQUE(task_id,revision)
    )""")
    op.execute("""UPDATE workbench_capability_selections
        SET detail=detail-'method_selections',revision=revision+1
        WHERE detail ? 'method_selections'""")
    op.execute("""ALTER TABLE workbench_capability_selections
        ADD CONSTRAINT ck_conversation_selection_scope
        CHECK (NOT (detail ? 'method_selections'))""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_task_resource_decisions) THEN
            RAISE EXCEPTION 'Preserve task resource decisions and repair forward';
        END IF;
    END $$""")
    op.drop_constraint(
        "ck_conversation_selection_scope", "workbench_capability_selections"
    )
    op.drop_table("workbench_task_resource_decisions")
