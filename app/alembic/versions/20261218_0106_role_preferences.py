"""Freeze native policy at session creation and preserve retired fields for rollback."""

from alembic import op

revision = "20261218_0106"
down_revision = "20261218_0105"


def upgrade():
    op.execute("""
        ALTER TABLE workbench_user_prefs ADD COLUMN revision bigint NOT NULL DEFAULT 0 CHECK(revision>=0)
    """)
    op.execute("""
        CREATE TABLE workbench_preference_archive AS
        SELECT owner_actor_id, model, mcp_sources FROM workbench_user_prefs
        WHERE model IS NOT NULL OR mcp_sources IS NOT NULL
    """)
    op.execute("""
        ALTER TABLE workbench_user_prefs DROP COLUMN model, DROP COLUMN mcp_sources
    """)
    op.execute("""
        CREATE TABLE workbench_preference_receipts (
           owner_actor_id uuid NOT NULL REFERENCES workbench_user_prefs(owner_actor_id),
           operation uuid NOT NULL, revision bigint NOT NULL CHECK(revision>0),
           approval_policy varchar(32) NOT NULL, role_bindings jsonb NOT NULL, reviewer jsonb,
           at timestamptz NOT NULL DEFAULT clock_timestamp(),
           PRIMARY KEY(owner_actor_id,operation), UNIQUE(owner_actor_id,revision)
        )
    """)
    # Prior sessions used the current policy on every resume. Preserve the last
    # effective value, without claiming it was known when the session first opened.
    op.execute("""
        ALTER TABLE workbench_sessions ADD COLUMN native_approval varchar(32)
        NOT NULL DEFAULT 'on-request' CHECK(native_approval IN ('untrusted','on-request','never'))
    """)
    op.execute("""
        UPDATE workbench_sessions s SET native_approval=p.approval_policy
         FROM workbench_user_prefs p WHERE p.owner_actor_id=s.owner_actor_id
           AND p.approval_policy IN ('untrusted','never')
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
         LOCK TABLE workbench_user_prefs,workbench_preference_receipts,workbench_sessions
           IN ACCESS EXCLUSIVE MODE;
         IF EXISTS(SELECT FROM workbench_preference_receipts)
             OR EXISTS(SELECT FROM workbench_user_prefs WHERE revision>0)
         THEN RAISE EXCEPTION 'Keep preference receipts and session policy'; END IF;
        END $$
    """)
    op.execute("""
        ALTER TABLE workbench_user_prefs ADD COLUMN model varchar(128), ADD COLUMN mcp_sources jsonb
    """)
    op.execute("""
        UPDATE workbench_user_prefs p SET model=a.model,mcp_sources=a.mcp_sources
        FROM workbench_preference_archive a WHERE a.owner_actor_id=p.owner_actor_id
    """)
    op.drop_table("workbench_preference_archive")
    op.drop_table("workbench_preference_receipts")
    op.execute("ALTER TABLE workbench_user_prefs DROP COLUMN revision")
    op.execute("ALTER TABLE workbench_sessions DROP COLUMN native_approval")
