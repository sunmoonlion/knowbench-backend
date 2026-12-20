"""Remove only authorized program bytes after recording the owner's exact decision."""

from alembic import op

revision = "20261220_0143"
down_revision = "20261220_0142"


def _actions(*, deletion):
    extra = ",'delete'" if deletion else ""
    op.execute(f"""
        ALTER TABLE workbench_program_changes DROP CONSTRAINT ck_program_action,
          ADD CONSTRAINT ck_program_action CHECK (
            action IN ('disable','resume','withdraw','suspend','reopen','suspend_environment','reopen_environment'{extra})
            AND (action IN ('resume','reopen','suspend_environment','reopen_environment'))=(environment_fingerprint IS NOT NULL)
            AND (action IN ('suspend_environment','reopen_environment'))=(restriction_id IS NOT NULL)
            AND (NOT remains_disabled OR action IN ('reopen','reopen_environment'))
          )
    """)


def upgrade():
    _actions(deletion=True)
    op.execute("""
        ALTER TABLE workbench_registry_sources
          ADD COLUMN deletion_id uuid,
          ADD COLUMN cleanup_after timestamptz,
          ADD COLUMN erased_at timestamptz,
          ALTER COLUMN content DROP NOT NULL,
          ADD CONSTRAINT fk_program_deletion FOREIGN KEY(owner_actor_id,deletion_id)
            REFERENCES workbench_program_changes(owner_actor_id,operation_id)
            DEFERRABLE INITIALLY DEFERRED,
          ADD CONSTRAINT ck_program_deletion CHECK (
            (content IS NULL)=(erased_at IS NOT NULL)
            AND ((deletion_id IS NULL AND erased_at IS NULL AND cleanup_after IS NULL)
              OR (deletion_id IS NOT NULL AND kind='script' AND withdrawn_at IS NOT NULL
                  AND control_revision>0 AND (cleanup_after IS NULL)=(erased_at IS NOT NULL)))
          )
    """)
    op.execute("""
        CREATE INDEX ix_program_cleanup ON workbench_registry_sources(cleanup_after,owner_actor_id,source_id,version)
        WHERE cleanup_after IS NOT NULL
    """)
    # Reject resurrection, overwriting a queued version and clearing bytes
    # without a separately committed, immutable decision for this exact pin.
    op.execute("""
        CREATE FUNCTION workbench_guard_program_deletion() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF OLD.deletion_id IS NOT NULL AND (
              (NEW.owner_actor_id, NEW.source_id, NEW.version, NEW.digest, NEW.control_revision,
               NEW.deletion_id, NEW.withdrawn_at, NEW.name) IS DISTINCT FROM
              (OLD.owner_actor_id, OLD.source_id, OLD.version, OLD.digest, OLD.control_revision,
               OLD.deletion_id, OLD.withdrawn_at, OLD.name)
              OR OLD.erased_at IS NOT NULL
              OR (NEW.content IS NOT NULL AND NEW.content IS DISTINCT FROM OLD.content)
          ) THEN
            RAISE EXCEPTION 'Keep the original deleted program identity' USING ERRCODE='23514';
          END IF;
          IF NEW.content IS NULL AND NOT EXISTS (
            SELECT FROM workbench_program_changes c
            WHERE c.owner_actor_id=OLD.owner_actor_id AND c.operation_id=OLD.deletion_id
              AND c.action='delete' AND c.source_id=OLD.source_id AND c.version=OLD.version
              AND c.revision=OLD.control_revision AND c.digest=OLD.digest
              AND OLD.digest='sha256:' || encode(sha256(convert_to(OLD.content,'UTF8')),'hex')
          ) THEN
            RAISE EXCEPTION 'Missing original program deletion receipt' USING ERRCODE='23514';
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER workbench_guard_program_deletion
        BEFORE UPDATE ON workbench_registry_sources
        FOR EACH ROW WHEN (OLD.deletion_id IS NOT NULL OR NEW.deletion_id IS NOT NULL)
        EXECUTE FUNCTION workbench_guard_program_deletion()
    """)


def downgrade():
    op.execute("""
        LOCK TABLE workbench_registry_sources,workbench_program_changes IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_changes WHERE action='delete')
           OR EXISTS (SELECT FROM workbench_registry_sources WHERE deletion_id IS NOT NULL)
        THEN RAISE EXCEPTION 'Keep program deletion receipts and pending cleanup';
        END IF;
    END $$""")
    op.execute(
        "DROP TRIGGER workbench_guard_program_deletion ON workbench_registry_sources"
    )
    op.execute("DROP FUNCTION workbench_guard_program_deletion()")
    op.execute("DROP INDEX ix_program_cleanup")
    op.execute("""
        ALTER TABLE workbench_registry_sources
          DROP CONSTRAINT fk_program_deletion, DROP CONSTRAINT ck_program_deletion,
          ALTER COLUMN content SET NOT NULL,
          DROP COLUMN erased_at, DROP COLUMN cleanup_after, DROP COLUMN deletion_id
    """)
    _actions(deletion=False)
