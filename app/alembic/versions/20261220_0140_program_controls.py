"""Version-scoped program decisions, separate from the immutable source bytes."""

from alembic import op

revision = "20261220_0140"
down_revision = "20261220_0139"


def upgrade():
    # Existing withdrawals already prohibit execution. Never reactivate them.
    op.execute("""
        ALTER TABLE workbench_registry_sources
          ADD COLUMN control_revision integer NOT NULL DEFAULT 0 CHECK (control_revision>=0),
          ADD COLUMN disabled_at timestamptz,
          ADD COLUMN control_changed_at timestamptz,
          ADD CONSTRAINT ck_program_control CHECK (
            (control_revision=0 AND control_changed_at IS NULL AND disabled_at IS NULL) OR
            (kind='script' AND control_revision>0 AND control_changed_at IS NOT NULL
             AND (disabled_at IS NULL OR withdrawn_at IS NULL))
          )
    """)
    op.execute("""
        CREATE TABLE workbench_program_changes (
            owner_actor_id uuid NOT NULL, operation_id uuid NOT NULL,
            source_id uuid NOT NULL, version integer NOT NULL,
            digest text NOT NULL CHECK (digest ~ '^sha256:[0-9a-f]{64}$'),
            command_digest text NOT NULL CHECK (command_digest ~ '^[0-9a-f]{64}$'),
            revision integer NOT NULL CHECK (revision>0),
            action text NOT NULL CHECK (action IN ('disable','resume','withdraw')),
            impact jsonb NOT NULL, impact_digest text NOT NULL CHECK (impact_digest ~ '^[0-9a-f]{64}$'),
            environment_fingerprint text CHECK (environment_fingerprint ~ '^[0-9a-f]{64}$'),
            changed_at timestamptz NOT NULL,
            PRIMARY KEY(owner_actor_id, operation_id),
            UNIQUE(owner_actor_id, source_id, version, revision),
            FOREIGN KEY(owner_actor_id, source_id, version)
                REFERENCES workbench_registry_sources(owner_actor_id, source_id, version),
            CHECK ((action='resume')=(environment_fingerprint IS NOT NULL))
        )
    """)
    op.execute("""
        CREATE TRIGGER workbench_keep_program_change
        BEFORE UPDATE OR DELETE ON workbench_program_changes
        FOR EACH ROW EXECUTE FUNCTION workbench_keep_program_contract()
    """)
    op.execute("""
        CREATE TABLE workbench_program_notices (
            owner_actor_id uuid NOT NULL, operation_id uuid NOT NULL, seen_at timestamptz,
            PRIMARY KEY(owner_actor_id, operation_id),
            FOREIGN KEY(owner_actor_id, operation_id)
                REFERENCES workbench_program_changes(owner_actor_id, operation_id)
        )
    """)


def downgrade():
    op.execute(
        "LOCK TABLE workbench_registry_sources, workbench_program_changes IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_changes)
        OR EXISTS (SELECT FROM workbench_registry_sources WHERE control_revision<>0)
        THEN RAISE EXCEPTION 'Keep program control decisions and execution restrictions';
        END IF;
    END $$""")
    op.drop_table("workbench_program_notices")
    op.drop_table("workbench_program_changes")
    op.execute("""
        ALTER TABLE workbench_registry_sources DROP CONSTRAINT ck_program_control,
           DROP COLUMN control_revision, DROP COLUMN disabled_at, DROP COLUMN control_changed_at
    """)
