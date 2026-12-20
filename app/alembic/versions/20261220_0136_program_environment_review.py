"""Bind staff decisions to their request revision and isolated preparation."""

from alembic import op

revision = "20261220_0136"
down_revision = "20261220_0135"


def upgrade():
    op.execute("""
        CREATE TABLE workbench_environment_preparations (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            scope text NOT NULL CHECK (scope='cloud'),
            base_revision text NOT NULL CHECK (base_revision ~ '^[a-f0-9]{64}$'),
            requirements jsonb NOT NULL CHECK (jsonb_typeof(requirements)='object'),
            requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            requirements_digest text NOT NULL CHECK (requirements_digest ~ '^[a-f0-9]{64}$'),
            UNIQUE(scope, base_revision, requirements_digest)
        )
    """)
    op.execute("""
        ALTER TABLE workbench_program_environment_requests
        DROP CONSTRAINT workbench_program_environment_requests_state_check,
        ADD COLUMN reviewer uuid,
        ADD COLUMN preparation_id uuid REFERENCES workbench_environment_preparations(id),
        ADD CONSTRAINT environment_review_state CHECK (
            state IN ('pending','reviewing','preparing','verification','ready',
                'unavailable','disabled','stopped')
            AND (state = 'pending') = (reviewer IS NULL)
            AND (state NOT IN ('preparing','verification','ready') OR preparation_id IS NOT NULL)
            AND (state <> 'unavailable' OR nullif(trim(public_reason),'') IS NOT NULL)
        )
    """)
    op.execute("""
        CREATE INDEX ix_program_environment_reviewer
        ON workbench_program_environment_requests(reviewer, state, submitted_at, id)
    """)
    op.execute("""
        CREATE TABLE workbench_environment_decisions (
            actor_id uuid NOT NULL,
            operation_id uuid NOT NULL,
            request_id uuid NOT NULL REFERENCES workbench_program_environment_requests(id),
            revision integer NOT NULL CHECK (revision > 1),
            request_digest text NOT NULL CHECK (request_digest ~ '^[a-f0-9]{64}$'),
            action text NOT NULL CHECK (action IN ('claim','transfer','prepare','decline')),
            prior_reviewer uuid,
            reviewer uuid NOT NULL,
            preparation_id uuid REFERENCES workbench_environment_preparations(id),
            public_reason text,
            role text NOT NULL,
            policy_version text NOT NULL,
            conflict_check uuid NOT NULL,
            recipient_check uuid,
            decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(actor_id, operation_id),
            UNIQUE(request_id, revision),
            CHECK ((action='transfer') = (recipient_check IS NOT NULL)),
            CHECK ((action='decline') = (public_reason IS NOT NULL))
        )
    """)


def downgrade():
    op.execute("""
        LOCK TABLE workbench_program_environment_requests, workbench_environment_decisions,
                   workbench_environment_preparations IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_environment_decisions)
          OR EXISTS (SELECT FROM workbench_environment_preparations)
          OR EXISTS (SELECT FROM workbench_program_environment_requests WHERE reviewer IS NOT NULL)
        THEN RAISE EXCEPTION 'Keep program environment review evidence';
        END IF;
    END $$""")
    op.drop_table("workbench_environment_decisions")
    op.execute("""
        ALTER TABLE workbench_program_environment_requests
        DROP CONSTRAINT environment_review_state, DROP COLUMN reviewer, DROP COLUMN preparation_id,
        ADD CONSTRAINT workbench_program_environment_requests_state_check
        CHECK (state IN ('pending','preparing','verification','ready',
                         'unavailable','disabled','stopped'))
    """)
    op.drop_table("workbench_environment_preparations")
