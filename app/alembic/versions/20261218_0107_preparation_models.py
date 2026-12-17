"""Reopen only editable preparations for an explicit model and price review."""

from alembic import op

revision = "20261218_0107"
down_revision = "20261218_0106"

# The old revision may already be referenced from another window. Keep it and
# require a new preview. Do not infer any connection from current preferences.
EDITABLE = """
    SELECT DISTINCT ON (e.task_id) e.session_id,e.task_id,e.payload
    FROM workbench_session_events e
    JOIN workbench_tasks t ON t.id=e.task_id AND t.session_id=e.session_id
    WHERE e.event_type='task/formal_expert_preparation'
      AND t.profile_id='FIND_EXPERT' AND t.profile_version='5' AND t.state='SUCCEEDED'
      AND NOT EXISTS (
         SELECT 1 FROM workbench_session_events stop
         WHERE stop.task_id=e.task_id AND stop.event_type IN
           ('task/formal_expert_revised','task/formal_expert_ended',
            'task/formal_expert_execution_confirmed')
      )
    ORDER BY e.task_id, e.cursor DESC
"""


def upgrade():
    op.execute("LOCK TABLE workbench_session_events IN SHARE ROW EXCLUSIVE MODE")
    op.execute(f"""
        WITH latest AS ({EDITABLE}), pending AS (
           SELECT session_id,task_id,payload,
                  row_number() OVER(PARTITION BY session_id ORDER BY task_id) AS offset_no
           FROM latest WHERE NOT (payload->'bindings' ? 'model_choices')
        )
        INSERT INTO workbench_session_events(id,session_id,cursor,kind,event_type,task_id,payload)
        SELECT gen_random_uuid(),p.session_id,
               (SELECT max(cursor) FROM workbench_session_events WHERE session_id=p.session_id)+offset_no,
               'task','task/formal_expert_preparation',p.task_id,
               jsonb_set(
                  jsonb_set(p.payload,'{{revision}}',to_jsonb((p.payload->>'revision')::int+1)),
                  '{{bindings,model_choices}}','{{}}'::jsonb
               )
        FROM pending p
    """)


def downgrade():
    # Preserve the append-only history. The former service can read empty
    # selections but must never dispatch work that requires a particular pin.
    op.execute("LOCK TABLE workbench_session_events IN SHARE ROW EXCLUSIVE MODE")
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM ({EDITABLE}) latest
                       WHERE payload->'bindings'->'model_choices' <> '{{}}'::jsonb)
               OR EXISTS (SELECT 1 FROM workbench_tasks
                          WHERE pack_snapshot ? 'task_models'
                            AND state NOT IN ('SUCCEEDED','CANCELLED','REJECTED','FAILED'))
            THEN
                RAISE EXCEPTION 'Resolve active task model selections before downgrade';
            END IF;
        END $$
    """)
