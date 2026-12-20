"""Keep exact program requirements with each Skill edition, never live availability."""

from alembic import op

revision = "20261221_0155"
down_revision = "20261221_0154"


def upgrade():
    op.create_check_constraint(
        "skill_program_requirements",
        "workbench_capability_assets",
        """
        NOT (detail ? 'program_status') AND (
          NOT (detail ? 'program_requirements') OR (
            kind='skill' AND jsonb_typeof(detail->'program_requirements')='array'
            AND jsonb_array_length(detail->'program_requirements') BETWEEN 1 AND 30
            AND jsonb_array_length(detail->'program_requirements')=jsonb_array_length(
              jsonb_path_query_array(detail, '$.program_requirements[*] ? (
                @.type() == "object" && @.source_id.type() == "string"
                && @.source_id like_regex "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"
                && @.version.type() == "number" && @.version >= 1 && @.version <= 2147483647
                && @.version == @.version.floor()
                && @.digest.type() == "string" && @.digest like_regex "^sha256:[a-f0-9]{64}$"
                && @.contract_digest.type() == "string" && @.contract_digest like_regex "^sha256:[a-f0-9]{64}$"
                && @.purpose.type() == "string" && @.purpose != ""
                && (@.origin == "confirmed" || (@.origin == "declared" && !exists(@.suggestion)))
                && !exists(@.connection_id) && !exists(@.status)
              )')
            )
          )
        )
        """,
    )


def downgrade():
    op.execute("LOCK TABLE workbench_capability_assets IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM workbench_capability_assets WHERE detail ? 'program_requirements')
            THEN RAISE EXCEPTION 'Preserve installed Skill program requirements'; END IF;
        END $$;
    """)
    op.drop_constraint(
        "skill_program_requirements", "workbench_capability_assets", type_="check"
    )
