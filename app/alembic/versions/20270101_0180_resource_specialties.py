"""Personal classification receipts. No resource, authorization or usage is rewritten."""

from alembic import op

revision = "20270101_0180"
down_revision = "20270101_0179"


def upgrade():
    op.execute("""CREATE TABLE workbench_resource_specialties(
        owner_actor_id uuid NOT NULL,
        operation uuid NOT NULL,
        request_hash text NOT NULL,
        kind text NOT NULL CHECK(kind IN ('mcp','skill','program')),
        asset_id uuid NOT NULL,
        entry text NOT NULL,
        definition text NOT NULL,
        asset_revision integer NOT NULL CHECK(asset_revision>0),
        revision integer NOT NULL CHECK(revision>0),
        classification_revision integer NOT NULL CHECK(classification_revision>0),
        affiliations jsonb NOT NULL CHECK(jsonb_typeof(affiliations)='object'),
        paths text[] NOT NULL,
        decided_at timestamptz NOT NULL DEFAULT statement_timestamp(),
        PRIMARY KEY(owner_actor_id, operation),
        UNIQUE(owner_actor_id, kind, asset_id, entry, definition, revision)
    )""")


def downgrade():
    op.execute("""DO $$ BEGIN
        LOCK TABLE workbench_resource_specialties IN ACCESS EXCLUSIVE MODE;
        IF EXISTS(SELECT 1 FROM workbench_resource_specialties) THEN
            RAISE EXCEPTION 'Keep resource classification receipts';
        END IF;
        DROP TABLE workbench_resource_specialties;
    END $$""")
