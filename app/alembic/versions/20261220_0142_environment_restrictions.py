"""Fence one exact cloud revision independently of program and owner decisions."""

from alembic import op

revision = "20261220_0142"
down_revision = "20261220_0141"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_environment_restrictions (
            id uuid PRIMARY KEY,
            fingerprint text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
            revision integer NOT NULL CHECK (revision>0),
            action text NOT NULL CHECK (action IN ('suspend_environment','reopen_environment')),
            command_digest text NOT NULL CHECK (command_digest ~ '^[0-9a-f]{64}$'),
            impact_digest text NOT NULL CHECK (impact_digest ~ '^[0-9a-f]{64}$'),
            impact jsonb NOT NULL, reported_version integer NOT NULL CHECK(reported_version>0),
            changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE(fingerprint,revision),
            CHECK ((revision%2=1)=(action='suspend_environment'))
        )
    """)
    op.execute("""
        CREATE TRIGGER workbench_keep_environment_restriction
        BEFORE UPDATE OR DELETE ON workbench_environment_restrictions
        FOR EACH ROW EXECUTE FUNCTION workbench_keep_program_contract()
    """)
    op.execute("""
        ALTER TABLE workbench_program_interventions
          ALTER COLUMN notice_id DROP NOT NULL,
          ADD COLUMN restriction_id uuid UNIQUE REFERENCES workbench_environment_restrictions(id),
          ADD CONSTRAINT ck_intervention_target CHECK ((notice_id IS NULL)<>(restriction_id IS NULL))
    """)
    op.execute("""
        ALTER TABLE workbench_registry_sources DROP COLUMN disabled_at,
            ADD COLUMN environment_suspended_at timestamptz
    """)
    op.execute("""
        ALTER TABLE workbench_registry_sources ADD COLUMN disabled_at timestamptz
            GENERATED ALWAYS AS (least(owner_disabled_at,suspended_at,environment_suspended_at)) STORED
    """)
    op.execute("""
        ALTER TABLE workbench_program_changes DROP CONSTRAINT ck_program_action,
          ADD COLUMN restriction_id uuid REFERENCES workbench_environment_restrictions(id),
          ADD CONSTRAINT ck_program_action CHECK (
            action IN ('disable','resume','withdraw','suspend','reopen','suspend_environment','reopen_environment')
            AND (action IN ('resume','reopen','suspend_environment','reopen_environment'))=(environment_fingerprint IS NOT NULL)
            AND (action IN ('suspend_environment','reopen_environment'))=(restriction_id IS NOT NULL)
            AND (NOT remains_disabled OR action IN ('reopen','reopen_environment'))
          )
    """)
    # Serialize new registrations/selections with the impact check. An unexecutable
    # draft can be saved during a hold. An image cannot be selected during one.
    op.execute("""
        CREATE FUNCTION workbench_fence_environment() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            fp text;
            restriction workbench_environment_restrictions%ROWTYPE;
        BEGIN
          IF TG_TABLE_NAME='workbench_registry_sources' THEN
            IF NEW.kind<>'script' OR NEW.program_contract->'environment' IS DISTINCT FROM
              '{"runtime":"python","version":"3.13","dependencies":[]}'::jsonb THEN RETURN NEW; END IF;
            fp:='cb97c2ae8892e875432cf4a2d0fe84b3a50ab594866983554db49bc6be710c67';
          ELSE
            fp:=NEW.fingerprint;
          END IF;
          PERFORM pg_advisory_xact_lock_shared(hashtextextended(fp,142));
          SELECT * INTO restriction FROM workbench_environment_restrictions
             WHERE fingerprint=fp ORDER BY revision DESC LIMIT 1;
          IF restriction.action='suspend_environment' THEN
            IF TG_TABLE_NAME='workbench_registry_sources' THEN
                NEW.environment_suspended_at:=restriction.changed_at;
            ELSE
                RAISE EXCEPTION 'Program environment is suspended';
            END IF;
          END IF;
          RETURN NEW;
        END $$;
    """)
    for table in (
        "workbench_registry_sources",
        "workbench_program_environment_selections",
    ):
        op.execute(f"""CREATE TRIGGER workbench_environment_fence
            BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION workbench_fence_environment()""")


def downgrade():
    op.execute("""
        LOCK TABLE workbench_registry_sources, workbench_program_environment_selections,
            workbench_program_changes, workbench_program_interventions, workbench_environment_restrictions
            IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_environment_restrictions)
        OR EXISTS (SELECT FROM workbench_registry_sources WHERE environment_suspended_at IS NOT NULL)
        THEN RAISE EXCEPTION 'Keep environment restrictions and receipts';
        END IF;
    END $$""")
    for table in (
        "workbench_registry_sources",
        "workbench_program_environment_selections",
    ):
        op.execute(f"DROP TRIGGER workbench_environment_fence ON {table}")
    op.execute("DROP FUNCTION workbench_fence_environment()")
    op.execute("""
        ALTER TABLE workbench_program_changes DROP CONSTRAINT ck_program_action,
          DROP COLUMN restriction_id, ADD CONSTRAINT ck_program_action CHECK (
            action IN ('disable','resume','withdraw','suspend','reopen')
            AND ((action IN ('resume','reopen'))=(environment_fingerprint IS NOT NULL))
            AND (NOT remains_disabled OR action='reopen')
          )
    """)
    op.execute("ALTER TABLE workbench_registry_sources DROP COLUMN disabled_at")
    op.execute("""
        ALTER TABLE workbench_registry_sources DROP COLUMN environment_suspended_at,
          ADD COLUMN disabled_at timestamptz
            GENERATED ALWAYS AS (least(owner_disabled_at,suspended_at)) STORED
    """)
    op.execute("""
        ALTER TABLE workbench_program_interventions DROP CONSTRAINT ck_intervention_target,
          DROP COLUMN restriction_id, ALTER COLUMN notice_id SET NOT NULL
    """)
    op.drop_table("workbench_environment_restrictions")
