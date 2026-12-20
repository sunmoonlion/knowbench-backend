"""Pin structured program interfaces and runtime requirements to each revision."""

from alembic import op

revision = "20261220_0134"
down_revision = "20261219_0133"


def upgrade():
    op.execute(
        "ALTER TABLE workbench_registry_sources ADD COLUMN program_contract jsonb"
    )
    op.execute("""
        ALTER TABLE workbench_registry_sources
        ADD CONSTRAINT ck_registry_program_contract CHECK (
            program_contract IS NULL OR (
                jsonb_typeof(program_contract) = 'object'
                AND jsonb_typeof(program_contract->'purpose') = 'string'
                AND jsonb_typeof(program_contract->'input_schema') = 'object'
                AND jsonb_typeof(program_contract->'output_schema') = 'object'
                AND jsonb_typeof(program_contract->'entrypoint') = 'object'
                AND jsonb_typeof(program_contract->'environment') = 'object'
            )
        )
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM workbench_registry_sources
                WHERE program_contract IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Keep structured program contracts and revisions';
            END IF;
        END $$
    """)
    op.execute(
        "ALTER TABLE workbench_registry_sources DROP CONSTRAINT ck_registry_program_contract"
    )
    op.execute("ALTER TABLE workbench_registry_sources DROP COLUMN program_contract")
