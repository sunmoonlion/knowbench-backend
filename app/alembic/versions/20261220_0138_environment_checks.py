"""Metered preparation checks and per-request acceptance of a specific result."""

from alembic import op

revision = "20261220_0138"
down_revision = "20261220_0137"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_environment_checks (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            preparation_id uuid NOT NULL REFERENCES workbench_environment_preparations(id),
            revision integer NOT NULL CHECK (revision > 0),
            actor_id uuid NOT NULL,
            operation_id uuid NOT NULL,
            policy_version text NOT NULL,
            grant_digest text NOT NULL CHECK (grant_digest ~ '^[a-f0-9]{64}$'),
            executor_digest text NOT NULL CHECK (executor_digest ~ '^[a-f0-9]{64}$'),
            image jsonb NOT NULL CHECK (jsonb_typeof(image)='object'),
            challenge text NOT NULL CHECK (challenge ~ '^[a-f0-9]{64}$'),
            state text NOT NULL DEFAULT 'checking'
                CHECK (state IN ('checking','cleaning','passed','failed')),
            reason text,
            evidence jsonb CHECK (jsonb_typeof(evidence)='object'),
            submitted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            poll_after timestamptz DEFAULT clock_timestamp() + interval '120 seconds',
            completed_at timestamptz,
            UNIQUE (actor_id, operation_id),
            UNIQUE (preparation_id, revision),
            UNIQUE (preparation_id, id),
            CHECK ((state IN ('passed','failed')) = (completed_at IS NOT NULL)),
            CHECK ((poll_after IS NULL) = (completed_at IS NOT NULL)),
            CHECK (state <> 'checking' OR (evidence IS NULL AND reason IS NULL)),
            CHECK (state <> 'passed' OR (evidence IS NOT NULL AND reason IS NULL)),
            CHECK (state <> 'failed' OR reason IS NOT NULL)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX ux_environment_check_active
        ON workbench_environment_checks(preparation_id) WHERE state <> 'failed'
    """)
    op.execute("""
        CREATE INDEX ix_environment_check_due
        ON workbench_environment_checks(executor_digest,poll_after) WHERE poll_after IS NOT NULL
    """)
    op.execute("""
        ALTER TABLE workbench_environment_decisions
        DROP CONSTRAINT workbench_environment_decisions_action_check,
        ADD COLUMN check_id uuid,
        ADD FOREIGN KEY (preparation_id,check_id)
            REFERENCES workbench_environment_checks(preparation_id,id),
        ADD CONSTRAINT verified_check CHECK (
          (action='verify')=(check_id IS NOT NULL)
          AND (check_id IS NULL OR preparation_id IS NOT NULL)
        ),
        ADD CHECK (action IN ('claim','transfer','prepare','decline','verify'))
    """)


def downgrade():
    op.execute("""
        LOCK TABLE workbench_environment_decisions, workbench_environment_checks
        IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_environment_checks)
        THEN RAISE EXCEPTION 'Keep environment check evidence';
        END IF;
    END $$""")
    op.execute("""
        ALTER TABLE workbench_environment_decisions
        DROP CONSTRAINT workbench_environment_decisions_action_check,
        DROP COLUMN check_id,
        ADD CHECK (action IN ('claim','transfer','prepare','decline'))
    """)
    op.drop_table("workbench_environment_checks")
