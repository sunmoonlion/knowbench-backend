"""Attach original usage to the verified commission. No new ledger entries."""

import sqlalchemy as sa

from alembic import op

revision = "20261218_0110"
down_revision = "20261218_0109"


def upgrade():
    op.execute(
        "LOCK TABLE workbench_tasks, workbench_session_events IN SHARE ROW EXCLUSIVE MODE"
    )
    op.execute("""
    CREATE TABLE workbench_budget_members (
      task_id uuid PRIMARY KEY REFERENCES workbench_tasks(id) ON DELETE CASCADE,
      root_id uuid NOT NULL REFERENCES workbench_tasks(id) ON DELETE CASCADE,
      decision text NOT NULL CHECK(decision IN
        ('initial','unset','confirmed','uncapped','unverified','member','historical')),
      ceiling numeric CHECK(ceiling>=0 AND ceiling<'Infinity'::numeric),
      approved_by uuid REFERENCES workbench_tasks(id),
      received_key text CHECK(received_key ~ '^expert-request-[0-9a-f]{64}$'),
      CHECK((task_id=root_id) = (decision <> 'member')),
      CHECK((decision IN ('confirmed','uncapped')) = (approved_by IS NOT NULL)),
      CHECK((decision IN ('initial','confirmed')) = (ceiling IS NOT NULL))
    )""")
    op.execute(
        "CREATE INDEX workbench_budget_root ON workbench_budget_members(root_id)"
    )
    op.execute(
        "CREATE INDEX workbench_original_request ON workbench_budget_members(received_key) WHERE received_key IS NOT NULL"
    )
    # Require the host receipt AND its reverse link. An old execution had a
    # local limit only. Never turn it into a new aggregate approval.
    op.execute("""
    WITH RECURSIVE edges AS (
      SELECT p.id parent, c.id child,
        count(*) OVER(PARTITION BY c.id) n,
        count(*) FILTER (WHERE e.event_type<>'task/temporary_planning_round')
          OVER(PARTITION BY p.id) successors
      FROM workbench_session_events e
      JOIN workbench_tasks p ON p.id=e.task_id AND p.session_id=e.session_id
      JOIN workbench_tasks c ON c.id::text=CASE WHEN e.event_type='task/temporary_planning_round'
         THEN e.payload->>'planning_task' ELSE e.payload->>'task_id' END
        AND p.owner_actor_id=c.owner_actor_id AND p.tenant=c.tenant
        AND p.project_id IS NOT DISTINCT FROM c.project_id
        AND p.budget->>'currency'=c.budget->>'currency'
      WHERE p.profile_id='FIND_EXPERT' AND p.profile_version='5'
        AND ( (e.event_type='task/formal_expert_revised'
          AND c.profile_id='FIND_EXPERT' AND c.profile_version='5'
          AND c.original_input#>>'{input,revises}'=p.id::text)
        OR (p.session_id=c.session_id AND e.event_type='task/temporary_planning_round'
          AND c.profile_id='FIND_EXPERT' AND c.profile_version='7'
          AND c.original_input#>>'{input,origin_task}'=p.id::text)
        OR (p.session_id=c.session_id AND e.event_type='task/formal_expert_execution_confirmed'
          AND c.pack_source='formal-expert' AND c.pack_digest=e.payload->>'snapshot_digest'
          AND c.pack_snapshot->>'match_task_id'=p.id::text
          AND c.original_input#>>'{input,match_task_id}'=p.id::text))
    ), lineage(root,task_id) AS (
       SELECT id,id FROM workbench_tasks
       WHERE profile_id='FIND_EXPERT' AND profile_version='5'
       AND original_input#>>'{input,revises}' IS NULL
       UNION
       SELECT l.root,e.child FROM lineage l JOIN edges e ON e.parent=l.task_id
       WHERE e.n=1 AND e.successors<=1
    ), roots AS (
       SELECT t.id,coalesce(l.root,t.id) AS root,CASE
         WHEN l.root IS NOT NULL AND t.id<>l.root THEN 'member'
         WHEN t.pack_source='formal-expert' OR (t.profile_id='FIND_EXPERT'
           AND (l.root IS NULL OR EXISTS(SELECT 1 FROM lineage z JOIN edges e ON e.parent=z.task_id
             WHERE z.root=t.id AND (e.n<>1 OR e.successors>1)))) THEN 'unverified'
         WHEN EXISTS(SELECT 1 FROM lineage z JOIN workbench_tasks u ON u.id=z.task_id
            WHERE z.root=t.id AND u.pack_source='formal-expert') THEN 'historical'
         WHEN t.budget->>'limit' IS NULL THEN 'unset' ELSE 'initial' END AS decision,
         (t.budget->>'limit')::numeric AS cap
       FROM workbench_tasks t LEFT JOIN lineage l ON l.task_id=t.id
    )
    INSERT INTO workbench_budget_members(task_id,root_id,decision,ceiling)
    SELECT id,root,decision,CASE WHEN decision='initial' THEN cap END FROM roots
    """)
    op.execute("""
    UPDATE workbench_budget_members b SET received_key=t.idempotency_key
    FROM workbench_tasks t WHERE b.task_id=t.id AND t.profile_id='FIND_EXPERT'
    AND t.profile_version='5' AND t.idempotency_key ~ '^expert-request-[0-9a-f]{64}$'
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_budget_members IN ACCESS EXCLUSIVE MODE")
    if (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT EXISTS(SELECT FROM workbench_budget_members WHERE approved_by IS NOT NULL)"
            )
        )
        .scalar_one()
    ):
        raise RuntimeError("Preserve confirmed commission limits")
    op.drop_table("workbench_budget_members")
