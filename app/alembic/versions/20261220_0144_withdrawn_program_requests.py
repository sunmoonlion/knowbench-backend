"""Close the request of a withdrawn version without cancelling shared preparations."""

from alembic import op

revision = "20261220_0144"
down_revision = "20261220_0143"


def _states(*, allow_unassigned_stop):
    extra = ",'stopped'" if allow_unassigned_stop else ""
    op.execute(f"""
        ALTER TABLE workbench_program_environment_requests
        DROP CONSTRAINT environment_review_state,
        ADD CONSTRAINT environment_review_state CHECK (
            state IN ('pending','reviewing','preparing','verification','ready',
                      'unavailable','disabled','stopped')
            AND (state <> 'pending' OR reviewer IS NULL)
            AND (state IN ('pending','preparing','verification'{extra}) OR reviewer IS NOT NULL)
            AND (state NOT IN ('preparing','verification','ready') OR preparation_id IS NOT NULL)
            AND (state <> 'unavailable' OR nullif(trim(public_reason),'') IS NOT NULL)
        )
    """)


def upgrade():
    _states(allow_unassigned_stop=True)
    # The review desk already excludes withdrawn versions. Close only their
    # unfinishable requests. Preserve all decisions and work already started.
    op.execute("""
        UPDATE workbench_program_environment_requests r
        SET state='stopped',revision=r.revision+1,updated_at=clock_timestamp()
        FROM workbench_registry_sources s
        WHERE r.owner_actor_id=s.owner_actor_id AND r.source_id=s.source_id
          AND r.source_version=s.version AND r.source_digest=s.digest
          AND s.withdrawn_at IS NOT NULL AND s.kind='script'
          AND r.state IN ('pending','reviewing','preparing','verification')
    """)


def downgrade():
    op.execute(
        "LOCK TABLE workbench_program_environment_requests IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_environment_requests
                   WHERE state='stopped' AND reviewer IS NULL) THEN
            RAISE EXCEPTION 'Keep stopped requests without a reviewer';
        END IF;
    END $$""")
    _states(allow_unassigned_stop=False)
