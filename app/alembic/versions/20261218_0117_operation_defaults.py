"""Replace whole-account switches with reviewed operation preferences."""

from alembic import op

revision = "20261218_0117"
down_revision = "20261218_0116"


def upgrade():
    op.execute("""
    CREATE TABLE workbench_operation_defaults(
      owner_actor_id uuid NOT NULL, connection_id uuid NOT NULL, revision bigint NOT NULL CHECK(revision>0),
      asset_revision bigint NOT NULL CHECK(asset_revision>0),
      operation_id uuid, request_digest text,
      reason text NOT NULL CHECK(reason IN ('saved','legacy','inactive','renewed')),
      basis text, choices jsonb NOT NULL, saved_at timestamptz NOT NULL DEFAULT now(),
      PRIMARY KEY(owner_actor_id,connection_id,revision),
      UNIQUE(owner_actor_id,operation_id),
      CHECK((reason='saved')=(operation_id IS NOT NULL)),
      CHECK((reason='saved')=(request_digest IS NOT NULL))
    )""")
    op.execute("""INSERT INTO workbench_operation_defaults(owner_actor_id,connection_id,revision,asset_revision,reason,choices)
      SELECT owner_actor_id,id,1,revision,'legacy','{}'::jsonb FROM workbench_capability_assets
      WHERE default_selected AND kind='connection'""")
    op.drop_column("workbench_capability_assets", "default_selected")


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS(SELECT FROM workbench_operation_defaults)
        THEN RAISE EXCEPTION 'Keep reviewed operation defaults';
        END IF;
    END $$""")
    op.execute(
        "ALTER TABLE workbench_capability_assets ADD COLUMN default_selected boolean NOT NULL DEFAULT false"
    )
    op.drop_table("workbench_operation_defaults")
