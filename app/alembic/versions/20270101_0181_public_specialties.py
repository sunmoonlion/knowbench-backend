"""Public and platform classification corrections, never a personal installation."""

from alembic import op

revision = "20270101_0181"
down_revision = "20270101_0180"


def upgrade() -> None:
    op.execute("""CREATE TABLE workbench_public_specialties(
        actor_id uuid NOT NULL,
        operation uuid NOT NULL,
        request_hash text NOT NULL CHECK(request_hash ~ '^[0-9a-f]{64}$'),
        kind text NOT NULL CHECK(kind IN ('mcp','skill','program')),
        source text NOT NULL CHECK(length(source) BETWEEN 1 AND 128),
        entry text NOT NULL CHECK(length(entry) BETWEEN 1 AND 256),
        asset_revision integer NOT NULL CHECK(asset_revision>0),
        definition text NOT NULL CHECK(definition ~ '^[0-9a-f]{64}$'),
        revision integer NOT NULL CHECK(revision>0),
        classification_revision integer NOT NULL CHECK(classification_revision>0),
        affiliations jsonb NOT NULL CHECK(jsonb_typeof(affiliations)='object'),
        paths text[] NOT NULL,
        checked_by text NOT NULL,
        policy text NOT NULL,
        independence uuid,
        decided_at timestamptz NOT NULL DEFAULT statement_timestamp(),
        PRIMARY KEY(actor_id,operation),
        UNIQUE(kind,source,entry,asset_revision,definition,revision),
        CHECK((kind='mcp' AND checked_by='knowbench.integration' AND independence IS NOT NULL)
           OR (kind<>'mcp' AND checked_by='knowbench.manager' AND independence IS NULL))
    )""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        LOCK TABLE workbench_public_specialties IN ACCESS EXCLUSIVE MODE;
        IF EXISTS(SELECT 1 FROM workbench_public_specialties) THEN
            RAISE EXCEPTION 'Keep public classification receipts';
        END IF;
        DROP TABLE workbench_public_specialties;
    END $$""")
