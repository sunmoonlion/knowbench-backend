"""Owner-bound resource maintenance. No resource selection or continuation authority."""

from alembic import op

revision = "20261218_0115"
down_revision = "20261218_0114"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_resource_handoffs (
          reference uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          owner_actor_id uuid NOT NULL, operation_id uuid NOT NULL,
          request_digest text NOT NULL, kind text NOT NULL CHECK(kind IN ('mcp','skill')),
          session_id uuid NOT NULL, task_id uuid, request_id text, basis_digest text NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          expires_at timestamptz NOT NULL DEFAULT now()+interval '30 minutes',
          status text NOT NULL DEFAULT 'open' CHECK(status IN ('open','authorizing','cancelled','unknown','completed')),
          result_revision bigint NOT NULL DEFAULT 0,
          asset_id uuid, asset_revision bigint,
          UNIQUE(owner_actor_id,operation_id),
          CHECK(request_id IS NULL OR task_id IS NOT NULL),
          CHECK((asset_id IS NULL)=(asset_revision IS NULL)),
          CHECK((status='completed')=(asset_id IS NOT NULL))
        )
    """)
    op.execute("""
        CREATE TABLE workbench_oauth_receipts (
          state_hash text PRIMARY KEY, callback_digest text NOT NULL, owner_actor_id uuid NOT NULL, provider_id text NOT NULL,
          handoff_id uuid REFERENCES workbench_resource_handoffs(reference),
          locale text NOT NULL CHECK(locale IN ('zh-CN','en')),
          status text NOT NULL CHECK(status IN ('pending','cancelled','unknown','completed')),
          created_at timestamptz NOT NULL DEFAULT now(), asset_id uuid, asset_revision bigint,
          CHECK((asset_id IS NULL)=(asset_revision IS NULL)),
          CHECK((status='completed')=(asset_id IS NOT NULL))
        )
    """)


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_resource_handoffs)
           OR EXISTS (SELECT FROM workbench_oauth_receipts)
           OR EXISTS (SELECT FROM workbench_connection_oauth WHERE context->>'handoff_id' IS NOT NULL)
        THEN RAISE EXCEPTION 'Preserve issued handoffs, callbacks and receipts';
        END IF;
    END $$""")
    op.drop_table("workbench_oauth_receipts")
    op.drop_table("workbench_resource_handoffs")
