"""Release ownership separately from the lifecycle of a preparation job."""

from alembic import op

revision = "20261220_0137"
down_revision = "20261220_0136"


def upgrade():
    op.execute("""
        ALTER TABLE workbench_program_environment_requests
        DROP CONSTRAINT environment_review_state,
        ADD CONSTRAINT environment_review_state CHECK (
            state IN ('pending','reviewing','preparing','verification','ready',
                      'unavailable','disabled','stopped')
            AND (state <> 'pending' OR reviewer IS NULL)
            AND (state IN ('pending','preparing','verification') OR reviewer IS NOT NULL)
            AND (state NOT IN ('preparing','verification','ready') OR preparation_id IS NOT NULL)
            AND (state <> 'unavailable' OR nullif(trim(public_reason),'') IS NOT NULL)
        )
    """)
    op.execute("""
        CREATE TABLE workbench_environment_releases (
            request_id uuid NOT NULL REFERENCES workbench_program_environment_requests(id),
            revision integer NOT NULL CHECK (revision > 1),
            prior_reviewer uuid NOT NULL,
            prior_state text NOT NULL CHECK (prior_state IN ('reviewing','preparing','verification')),
            policy_version text NOT NULL,
            released_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(request_id, revision)
        )
    """)


def downgrade():
    op.execute("""
        LOCK TABLE workbench_program_environment_requests, workbench_environment_releases
        IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_environment_releases) THEN
            RAISE EXCEPTION 'Keep program environment release history';
        END IF;
    END $$""")
    op.execute("""
        ALTER TABLE workbench_program_environment_requests
        DROP CONSTRAINT environment_review_state,
        ADD CONSTRAINT environment_review_state CHECK (
            state IN ('pending','reviewing','preparing','verification','ready',
                'unavailable','disabled','stopped')
            AND (state = 'pending') = (reviewer IS NULL)
            AND (state NOT IN ('preparing','verification','ready') OR preparation_id IS NOT NULL)
            AND (state <> 'unavailable' OR nullif(trim(public_reason),'') IS NOT NULL)
        )
    """)
    op.drop_table("workbench_environment_releases")
