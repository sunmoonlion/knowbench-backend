"""Index frozen validation requests for the author's revision history."""

from alembic import op

revision = "20261221_0162"
down_revision = "20261221_0161"


def upgrade():
    op.execute("""
        CREATE INDEX workbench_program_validation_history
        ON workbench_formal_validations
            (owner_actor_id,request_id,(request->>'workdraft_id'),created_at DESC,run_id DESC)
        WHERE caller='knowlab' AND request#>>'{draft,source,kind}'='registered_script'
    """)


def downgrade():
    op.drop_index(
        "workbench_program_validation_history",
        table_name="workbench_formal_validations",
    )
