"""Keep a platform restriction separate from the maintainer's own decision."""

from alembic import op

revision = "20261220_0141"
down_revision = "20261220_0140"


def upgrade():
    op.execute("""
        ALTER TABLE workbench_registry_sources RENAME COLUMN disabled_at TO owner_disabled_at
    """)
    op.execute("""
        ALTER TABLE workbench_registry_sources
          ADD COLUMN suspended_at timestamptz CHECK (
            suspended_at IS NULL OR (kind='script' AND control_revision>0)
          ),
          ADD COLUMN disabled_at timestamptz
            GENERATED ALWAYS AS (least(owner_disabled_at,suspended_at)) STORED
    """)
    op.execute("""
        ALTER TABLE workbench_program_changes
          DROP CONSTRAINT workbench_program_changes_action_check,
          DROP CONSTRAINT workbench_program_changes_check,
          ADD COLUMN remains_disabled boolean NOT NULL DEFAULT false,
          ADD CONSTRAINT ck_program_action CHECK (
            action IN ('disable','resume','withdraw','suspend','reopen')
            AND ((action IN ('resume','reopen'))=(environment_fingerprint IS NOT NULL))
            AND (NOT remains_disabled OR action='reopen')
          )
    """)
    op.execute("""
        CREATE TABLE workbench_program_interventions (
            actor_id uuid NOT NULL, operation_id uuid NOT NULL,
            owner_actor_id uuid NOT NULL, notice_id uuid NOT NULL,
            issue_id uuid NOT NULL REFERENCES runtime_issue(id),
            issue_revision integer NOT NULL CHECK (issue_revision>0),
            assignment_id uuid NOT NULL, call_id uuid NOT NULL REFERENCES workbench_calls(id),
            check_id uuid NOT NULL, role text NOT NULL CHECK (role='knowbench.runtime'),
            policy text NOT NULL, grant_digest text NOT NULL CHECK(grant_digest ~ '^[0-9a-f]{64}$'),
            reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 360),
            PRIMARY KEY(actor_id, operation_id),
            UNIQUE(owner_actor_id,notice_id),
            FOREIGN KEY(owner_actor_id,notice_id)
                REFERENCES workbench_program_changes(owner_actor_id,operation_id),
            CHECK(actor_id<>owner_actor_id)
        )
    """)
    op.execute("""
        CREATE TRIGGER workbench_keep_intervention
        BEFORE UPDATE OR DELETE ON workbench_program_interventions
        FOR EACH ROW EXECUTE FUNCTION workbench_keep_program_contract()
    """)


def downgrade():
    op.execute("""
        LOCK TABLE workbench_registry_sources, workbench_program_changes,
            workbench_program_interventions IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_interventions)
        OR EXISTS (SELECT FROM workbench_registry_sources WHERE suspended_at IS NOT NULL)
        OR EXISTS (SELECT FROM workbench_program_changes WHERE action IN ('suspend','reopen'))
        THEN RAISE EXCEPTION 'Keep platform restrictions and intervention receipts';
        END IF;
    END $$""")
    op.drop_table("workbench_program_interventions")
    op.execute("""
        ALTER TABLE workbench_program_changes
          DROP CONSTRAINT ck_program_action,
          DROP COLUMN remains_disabled,
          ADD CONSTRAINT workbench_program_changes_action_check
            CHECK (action IN ('disable','resume','withdraw')),
          ADD CONSTRAINT workbench_program_changes_check
            CHECK ((action='resume')=(environment_fingerprint IS NOT NULL))
    """)
    op.execute("ALTER TABLE workbench_registry_sources DROP COLUMN disabled_at")
    op.execute("ALTER TABLE workbench_registry_sources DROP COLUMN suspended_at")
    op.execute(
        "ALTER TABLE workbench_registry_sources RENAME COLUMN owner_disabled_at TO disabled_at"
    )
