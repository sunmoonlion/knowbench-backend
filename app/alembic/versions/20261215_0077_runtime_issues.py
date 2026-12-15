"""Keep staff work separate from the commission and its approval."""

import sqlalchemy as sa

from alembic import op

revision = "20261215_0077"
down_revision = "20261215_0076"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE runtime_issue (
          id uuid PRIMARY KEY,
          owner_id uuid NOT NULL REFERENCES auth_user(id),
          task_id uuid NOT NULL REFERENCES workbench_tasks(id),
          task_revision bigint NOT NULL,
          attempt_id uuid,
          step_index integer NOT NULL,
          category text NOT NULL CHECK(category IN ('progress','decision','receipt')),
          observed_state text NOT NULL, observed_at timestamptz NOT NULL,
          received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          due_at timestamptz,
          revision bigint NOT NULL DEFAULT 1 CHECK (revision>0),
          assignee uuid REFERENCES auth_user(id),
          assignment_id uuid UNIQUE,
          assigned_until timestamptz,
          UNIQUE (task_id,task_revision,category),
          CHECK ((assignee IS NULL) = (assignment_id IS NULL)),
          CHECK ((assignee IS NULL) = (assigned_until IS NULL)),
          CHECK (assignee <> owner_id)
        )
    """)
    op.execute("""
        CREATE INDEX runtime_issue_queue
          ON runtime_issue (assignee, due_at, id)
    """)
    op.execute("""
        CREATE TABLE runtime_issue_source (
          source text NOT NULL,
          actor_id uuid NOT NULL,
          operation_id uuid NOT NULL,
          issue_id uuid NOT NULL REFERENCES runtime_issue(id),
          recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          PRIMARY KEY(source,actor_id,operation_id)
        )
    """)
    op.execute("""
        CREATE TABLE runtime_issue_event (
          id uuid PRIMARY KEY,
          issue_id uuid NOT NULL REFERENCES runtime_issue(id),
          revision bigint NOT NULL,
          action text NOT NULL CHECK(action IN
             ('report','claim','handover','revoked','expired','conflict')),
          actor_id uuid REFERENCES auth_user(id),
          role text, policy text,
          operation_id uuid,
          request_digest text,
          prior_assignment uuid,
          assignment_id uuid,
          assignee uuid REFERENCES auth_user(id),
          reason text,
          check_id uuid, target_check_id uuid,
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          UNIQUE (issue_id,revision),
          UNIQUE (actor_id,operation_id)
        )
    """)
    op.execute("""
        CREATE TABLE runtime_issue_notice (
          event_id uuid PRIMARY KEY REFERENCES runtime_issue_event(id),
          sent_at timestamptz
        )
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE runtime_issue IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM runtime_issue)")):
        raise RuntimeError("Restore the issue and its assignment history together")
    op.drop_table("runtime_issue_notice")
    op.drop_table("runtime_issue_event")
    op.drop_table("runtime_issue_source")
    op.drop_table("runtime_issue")
