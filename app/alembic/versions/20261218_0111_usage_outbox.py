"""Freeze metering facts before trial cleanup. No replay of any task or provider."""

import sqlalchemy as sa

from alembic import op

revision = "20261218_0111"
down_revision = "20261218_0110"


def upgrade():
    # The upgrade and the writers use the same projection. Never join a late event
    # to the task or connection which happens to be active at read time.
    op.execute("""
    CREATE VIEW workbench_meter_facts AS
    WITH reports AS (
      SELECT e.id AS ref, e.session_id, coalesce(e.attempt_id,linked.id) AS attempt_id,
        e.task_id, e.created_at AS occurred,
        jsonb_build_object(
          'kind','conversation','model',e.payload#>>'{cost,model}',
          'provider',e.payload#>>'{cost,price,provider}',
          'price',e.payload#>>'{cost,price,source}',
          'currency',e.payload#>>'{cost,currency}',
          'units',e.payload#>'{cost,call_tokens}',
          'cumulative',e.payload#>'{cost,turn_tokens}',
          'estimate',e.payload#>>'{cost,call}',
          'stream',encode(sha256(convert_to(jsonb_build_array(e.session_id,
              e.payload->>'threadId',coalesce(nullif(e.payload->>'turnId',''),e.id::text)
          )::text,'UTF8')),'hex')) AS fact
      FROM workbench_session_events e
      LEFT JOIN LATERAL (
          SELECT (array_agg(a.id))[1] AS id FROM workbench_attempts a
          WHERE a.session_id=e.session_id AND (a.thread_id IS NULL OR a.thread_id=e.payload->>'threadId')
            AND (e.task_id IS NULL OR e.task_id=a.task_id)
            AND nullif(e.payload->>'turnId','') IS NOT NULL
            AND (a.refs->>'runtime_turn_id'=e.payload->>'turnId' OR a.turn_ids ? (e.payload->>'turnId'))
          HAVING count(*)=1
      ) linked ON e.attempt_id IS NULL
      WHERE e.event_type='thread/tokenUsage/updated' AND e.payload ? 'cost'
      UNION ALL
      SELECT a.id,a.session_id,a.id,a.task_id,a.updated_at,
        jsonb_build_object(
          'kind','instruction','model',coalesce(a.refs#>>'{instruction_usage,model}',
                                               a.refs#>>'{instruction_quote,model}'),
          'provider',a.refs#>>'{instruction_quote,provider}',
          'connection',a.refs#>>'{instruction_quote,credential_id}',
          'price',a.refs#>>'{instruction_quote,rates,source}',
          'currency',a.refs#>>'{instruction_quote,currency}',
          'units',a.refs#>'{instruction_usage,tokens}',
          'cumulative',a.refs#>'{instruction_usage,tokens}',
          'estimate',a.refs#>>'{instruction_usage,amount}',
          'stream',encode(sha256(convert_to(jsonb_build_array(
            a.refs#>>'{instruction_quote,base_url}',a.refs#>>'{instruction_usage,response_id}'
          )::text,'UTF8')),'hex'))
      FROM workbench_attempts a WHERE jsonb_typeof(a.refs->'instruction_usage')='object'
      UNION ALL
      SELECT b.script_call_id,a.session_id,b.attempt_id,b.task_id,b.created_at,
        jsonb_build_object('kind','script','currency',r.script_evidence->>'currency',
          'seconds',b.script_evidence->>'seconds','rate',r.script_evidence->>'per_container_second',
          'terms',b.script_evidence->>'tariff_digest','approved',r.script_evidence->>'tariff_digest',
          'estimate',b.amount::text,'stream',encode(sha256(uuid_send(b.script_call_id)),'hex'))
      FROM workbench_budget_ledger b
      JOIN workbench_attempts a ON a.id=b.attempt_id AND a.task_id=b.task_id
      LEFT JOIN workbench_budget_ledger r ON r.script_call_id=b.script_call_id
         AND r.task_id=b.task_id AND r.attempt_id=b.attempt_id AND r.entry='reserve'
      WHERE b.entry='consume' AND b.script_call_id IS NOT NULL
    )
    SELECT r.ref,s.owner_actor_id AS owner,r.occurred,r.fact || jsonb_build_object(
        'source',CASE
            WHEN s.origin='service-answer' OR t.pack_source='service-answer' THEN 'knowservice'
            WHEN s.origin='knowlab-test' OR t.pack_source IN ('knowlab-test','formal-test')
              OR EXISTS(SELECT FROM workbench_test_cases c WHERE c.session_id=s.id OR c.task_id=t.id)
              OR EXISTS(SELECT FROM workbench_projects p WHERE p.id=s.project_id AND p.purpose='knowlab-test')
              THEN 'knowlab'
            ELSE 'knowbench' END,
        'project',s.project_id,'session',s.id,'task',t.id,'attempt',a.id,
        'work',coalesce(m.root_id,t.id),'role',coalesce(a.role,s.kind),'step',a.step_id,
        'agent',s.agent_target) AS fact
    FROM reports r JOIN workbench_sessions s ON s.id=r.session_id
    LEFT JOIN workbench_attempts a ON a.id=r.attempt_id AND a.session_id=s.id
    LEFT JOIN workbench_tasks t ON t.id=coalesce(r.task_id,a.task_id)
              AND t.session_id=s.id AND t.owner_actor_id=s.owner_actor_id
    LEFT JOIN workbench_budget_members m ON m.task_id=t.id
    """)
    op.execute("""
        CREATE TABLE workbench_usage_outbox(
          ref uuid PRIMARY KEY,owner uuid NOT NULL,occurred timestamptz NOT NULL,
          fact jsonb NOT NULL CHECK(jsonb_typeof(fact)='object'),
          attempts integer NOT NULL DEFAULT 0,
          next_check timestamptz DEFAULT clock_timestamp(),
          issue text,ack jsonb,
          CHECK((next_check IS NULL)=(ack IS NOT NULL))
        )
    """)
    op.execute("""CREATE INDEX workbench_usage_pending ON workbench_usage_outbox
        (next_check,ref) WHERE next_check IS NOT NULL""")
    op.execute("""INSERT INTO workbench_usage_outbox(ref,owner,occurred,fact)
        SELECT ref,owner,occurred,fact FROM workbench_meter_facts""")


def downgrade():
    op.execute("LOCK TABLE workbench_usage_outbox IN ACCESS EXCLUSIVE MODE")
    if (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT EXISTS(SELECT FROM workbench_usage_outbox WHERE attempts>0)"
            )
        )
        .scalar_one()
    ):
        raise RuntimeError("Reconcile reported usage before rollback")
    op.drop_table("workbench_usage_outbox")
    op.execute("DROP VIEW workbench_meter_facts")
