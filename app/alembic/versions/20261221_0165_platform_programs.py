"""Register platform editions without assigning them to a customer's identity."""

from alembic import op

revision = "20261221_0165"
down_revision = "20261221_0164"
branch_labels = None
depends_on = None


def _replace_key(ddl):
    # Private FKs keep requiring the identical owner/source/version tuple. No
    # cascading drop, no backfill, no interval without constraints outside this DDL.
    op.execute(f"""
    DO $scope$
    DECLARE
        link record;
        restore text[] := ARRAY[]::text[];
        statement text;
    BEGIN
        LOCK TABLE workbench_registry_sources IN ACCESS EXCLUSIVE MODE;
        FOR link IN
            SELECT conrelid::regclass AS rel, conname, pg_get_constraintdef(oid) AS def
              FROM pg_constraint
             WHERE confrelid='workbench_registry_sources'::regclass
               AND conindid='workbench_registry_sources_key'::regclass
               AND contype='f'
             ORDER BY conrelid, conname
        LOOP
            restore := array_append(restore,
                format('ALTER TABLE %s ADD CONSTRAINT %I %s',link.rel,link.conname,link.def));
            EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I',link.rel,link.conname);
        END LOOP;
        ALTER TABLE workbench_registry_sources DROP CONSTRAINT workbench_registry_sources_key;
        {ddl}
        FOREACH statement IN ARRAY restore LOOP
            EXECUTE statement;
        END LOOP;
    END $scope$
    """)


def upgrade():
    op.execute(
        "ALTER TABLE workbench_registry_sources RENAME CONSTRAINT workbench_registry_sources_pkey TO workbench_registry_sources_key"
    )
    _replace_key("""
        ALTER TABLE workbench_registry_sources
          ALTER COLUMN owner_actor_id DROP NOT NULL,
          ADD COLUMN platform_release text,
          ADD CONSTRAINT workbench_registry_sources_key
            UNIQUE NULLS NOT DISTINCT(owner_actor_id,source_id,version),
          ADD CONSTRAINT ck_program_publisher CHECK (
            (owner_actor_id IS NOT NULL AND platform_release IS NULL)
            OR (owner_actor_id IS NULL AND platform_release IS NOT NULL
                AND platform_release ~ '^sha256:[a-f0-9]{64}$'
                AND kind='script' AND program_contract IS NOT NULL AND registered_at IS NOT NULL)
          );
    """)
    op.create_index(
        "ix_registry_publisher",
        "workbench_registry_sources",
        ["source_id", "owner_actor_id"],
    )


def downgrade():
    op.drop_index("ix_registry_publisher", table_name="workbench_registry_sources")
    _replace_key("""
        IF EXISTS (SELECT FROM workbench_registry_sources WHERE owner_actor_id IS NULL) THEN
            RAISE EXCEPTION 'Keep platform program releases and their receipts';
        END IF;
        ALTER TABLE workbench_registry_sources
          DROP CONSTRAINT ck_program_publisher,
          DROP COLUMN platform_release,
          ALTER COLUMN owner_actor_id SET NOT NULL,
          ADD CONSTRAINT workbench_registry_sources_pkey PRIMARY KEY(owner_actor_id,source_id,version);
    """)
