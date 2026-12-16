"""Keep owner control independent of task progress, approvals and agent availability."""

from alembic import op

revision = "20261216_0094"
down_revision = "20261216_0093"


def upgrade() -> None:
    op.execute("""ALTER TABLE workbench_tasks
        ADD COLUMN control_revision bigint NOT NULL DEFAULT 0 CHECK(control_revision>=0),
        ADD COLUMN paused_at timestamptz""")
    # Only prior explicit control decisions contribute to the generation.
    op.execute("""UPDATE workbench_tasks t SET control_revision=d.revision
        FROM (SELECT task_id,max((payload->>'revision')::bigint) AS revision
              FROM workbench_session_events WHERE event_type='task/control_decided'
              GROUP BY task_id) d
        WHERE t.id=d.task_id""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_tasks WHERE paused_at IS NOT NULL)
           OR EXISTS (SELECT FROM workbench_session_events
             WHERE event_type='task/control_decided'
               AND payload#>>'{request,action}' IN ('pause','resume')) THEN
            RAISE EXCEPTION 'Retain commission control decisions and repair forward';
        END IF;
    END $$""")
    op.drop_column("workbench_tasks", "paused_at")
    op.drop_column("workbench_tasks", "control_revision")
