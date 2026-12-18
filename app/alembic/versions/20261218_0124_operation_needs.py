"""Link a verified missing operation and its single continuation to the original user turn."""

from alembic import op

revision = "20261218_0124"
down_revision = "20261218_0123"


def upgrade():
    op.execute("""CREATE TABLE workbench_operation_needs (
      id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      owner_actor_id uuid NOT NULL, session_id uuid NOT NULL REFERENCES workbench_sessions(id),
      request_id varchar(128) NOT NULL, session_revision bigint NOT NULL, thread_id text NOT NULL, turn_id text NOT NULL,
      scope_id text NOT NULL, invocation_key text NOT NULL UNIQUE, call_id text NOT NULL,
      function_digest text NOT NULL, demand_digest text NOT NULL, demand jsonb NOT NULL,named_ids text[],
      raised_at timestamptz NOT NULL DEFAULT clock_timestamp(),
      state text NOT NULL DEFAULT 'open' CHECK(state IN ('open','declined','waiting','blocked','queued','cancelled')),
      decision_id uuid, decision_digest text, decided_at timestamptz, selected_revision bigint,
      choice jsonb, blocked_reason text, continuation_id varchar(128), cancelled_at timestamptz,
      FOREIGN KEY(owner_actor_id,request_id) REFERENCES workbench_turn_requests(owner_actor_id,request_id),
      FOREIGN KEY(owner_actor_id,continuation_id) REFERENCES workbench_turn_requests(owner_actor_id,request_id),
      UNIQUE(owner_actor_id,decision_id), UNIQUE(owner_actor_id,continuation_id),
      UNIQUE(owner_actor_id,request_id,demand_digest),
      CHECK((state='open')=(decision_id IS NULL) AND (decision_id IS NULL)=(decision_digest IS NULL)
                AND (decision_id IS NULL)=(decided_at IS NULL)),
      CHECK((state IN ('waiting','blocked','queued','cancelled'))=(choice IS NOT NULL)
                AND (choice IS NULL)=(selected_revision IS NULL)),
      CHECK((state='queued')=(continuation_id IS NOT NULL)),
      CHECK((state IN ('blocked','cancelled') AND blocked_reason IS NOT NULL) OR state='queued' OR (state IN ('open','declined','waiting') AND blocked_reason IS NULL)),
      CHECK((state='cancelled')=(cancelled_at IS NOT NULL))
    )""")
    op.execute("""CREATE UNIQUE INDEX workbench_one_continuation_per_question ON workbench_operation_needs(owner_actor_id,request_id)
      WHERE state IN ('waiting','queued','blocked','cancelled')""")
    op.execute(
        """CREATE INDEX workbench_operation_need_history ON workbench_operation_needs(owner_actor_id,session_id,raised_at DESC)"""
    )
    op.execute("""CREATE INDEX workbench_operation_need_ready ON workbench_operation_needs(decided_at)
      WHERE state='waiting'""")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT FROM workbench_operation_needs) THEN
        RAISE EXCEPTION 'Retain the original question, selection decision and continuation';
      END IF;
    END $$""")
    op.execute("DROP TABLE workbench_operation_needs")
