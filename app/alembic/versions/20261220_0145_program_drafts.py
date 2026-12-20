"""The center owns private work in progress and the receipt that closes it."""

from alembic import op

revision = "20261220_0145"
down_revision = "20261220_0144"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_program_drafts (
            owner_actor_id uuid NOT NULL,
            draft_id uuid NOT NULL,
            revision integer NOT NULL CHECK (revision > 0),
            stamp text NOT NULL CHECK (stamp ~ '^[0-9a-f]{64}$'),
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            origin_id uuid,
            origin_version integer,
            origin_digest text,
            fields jsonb,
            operation_id uuid,
            saved_id uuid,
            saved_version integer,
            PRIMARY KEY (owner_actor_id,draft_id),
            UNIQUE (owner_actor_id,operation_id),
            UNIQUE (owner_actor_id,saved_id,saved_version),
            FOREIGN KEY (owner_actor_id,origin_id,origin_version)
              REFERENCES workbench_registry_sources(owner_actor_id,source_id,version),
            FOREIGN KEY (owner_actor_id,saved_id,saved_version)
              REFERENCES workbench_registry_sources(owner_actor_id,source_id,version),
            CHECK (num_nonnulls(origin_id,origin_version,origin_digest) IN (0,3)
                AND (origin_digest IS NULL OR origin_digest ~ '^sha256:[0-9a-f]{64}$')),
            CHECK ((fields IS NULL)=(operation_id IS NOT NULL) AND jsonb_typeof(fields)='object'),
            CHECK ((saved_id IS NULL)=(saved_version IS NULL)
                AND (saved_id IS NULL OR (operation_id IS NOT NULL
                    AND saved_version=coalesce(origin_version,0)+1
                    AND (origin_id IS NULL OR saved_id=origin_id))))
        )
    """)
    op.execute("""
        CREATE INDEX ix_program_drafts_recent ON workbench_program_drafts
          (owner_actor_id,updated_at DESC,draft_id DESC) WHERE operation_id IS NULL
    """)
    op.execute("""
        CREATE INDEX ix_program_drafts_origin ON workbench_program_drafts
          (owner_actor_id,origin_id,origin_version) WHERE operation_id IS NULL
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_program_drafts IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_drafts) THEN
            RAISE EXCEPTION 'Keep private program drafts and registration receipts';
        END IF;
    END $$""")
    op.drop_table("workbench_program_drafts")
