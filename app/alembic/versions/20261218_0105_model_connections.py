"""Keep past credential IDs tied to the original recipient and work."""

from alembic import op

revision = "20261218_0105"
down_revision = "20261217_0104"


def upgrade():
    op.execute("""
      ALTER TABLE workbench_credentials
        ADD COLUMN connection_id uuid,
        ADD COLUMN revision bigint NOT NULL DEFAULT 1 CHECK(revision>0),
        ADD COLUMN updated_at timestamptz,
        ADD COLUMN replaced boolean NOT NULL DEFAULT false
    """)
    op.execute("""
      UPDATE workbench_credentials SET connection_id=id,
        updated_at=coalesce(revoked_at,created_at),
        status=CASE WHEN status='active'
           AND (base_url IS NULL OR cardinality(model_names)=0)
          THEN 'unverified' ELSE status END
    """)
    op.execute("""
      ALTER TABLE workbench_credentials
        ALTER COLUMN connection_id SET NOT NULL,
        ALTER COLUMN updated_at SET NOT NULL,
        ADD CONSTRAINT credential_owner_ref UNIQUE(owner_actor_id,id)
    """)
    op.execute("""CREATE UNIQUE INDEX wb_connection_current
      ON workbench_credentials(owner_actor_id,connection_id) WHERE NOT replaced""")
    op.execute("""CREATE INDEX wb_connection_history
      ON workbench_credentials(owner_actor_id,updated_at DESC,connection_id DESC)
      WHERE NOT replaced""")
    op.execute("""
      CREATE TABLE workbench_connection_changes (
        owner_actor_id uuid NOT NULL, operation uuid NOT NULL,
        credential_id uuid NOT NULL, revision bigint NOT NULL,
        action text NOT NULL CHECK(action IN ('create','update','revoke')),
        provider text NOT NULL, base_url text, model_names text[] NOT NULL,
        sandbox_id uuid, replaced_key boolean NOT NULL,
        at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY(owner_actor_id,operation),
        FOREIGN KEY(owner_actor_id,credential_id)
          REFERENCES workbench_credentials(owner_actor_id,id),
        UNIQUE(credential_id,revision)
      )
    """)


def downgrade():
    op.execute("""
      DO $$ BEGIN
        LOCK TABLE workbench_credentials,workbench_connection_changes
          IN ACCESS EXCLUSIVE MODE;
        IF EXISTS(SELECT FROM workbench_connection_changes)
            OR EXISTS(SELECT FROM workbench_credentials
                WHERE replaced OR revision<>1 OR status='unverified')
        THEN RAISE EXCEPTION 'Preserve changes and blocked recipients'; END IF;
      END $$
    """)
    op.drop_table("workbench_connection_changes")
    op.execute("""
      ALTER TABLE workbench_credentials DROP COLUMN connection_id,
        DROP COLUMN revision,DROP COLUMN updated_at,DROP COLUMN replaced,
        DROP CONSTRAINT credential_owner_ref
    """)
