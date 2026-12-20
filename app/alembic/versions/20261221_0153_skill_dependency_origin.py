"""Retain the source of each Skill dependency without inferring prior consent."""

from alembic import op

revision = "20261221_0153"
down_revision = "20261221_0152"


def upgrade():
    op.execute("LOCK TABLE workbench_capability_assets IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        WITH mapped AS (
            SELECT a.id, jsonb_agg(r.item || '{"origin":"unverified"}'::jsonb ORDER BY r.pos) AS items
              FROM workbench_capability_assets a
              CROSS JOIN LATERAL jsonb_array_elements(a.detail->'tool_requirements')
                  WITH ORDINALITY AS r(item,pos)
             WHERE a.kind='skill'
             GROUP BY a.id
        )
        UPDATE workbench_capability_assets a
           SET detail=jsonb_set(a.detail,'{tool_requirements}',m.items)
          FROM mapped m WHERE m.id=a.id
    """)
    op.execute("""
        ALTER TABLE workbench_capability_assets ADD CONSTRAINT skill_dependency_origin CHECK (
            kind <> 'skill' OR NOT (detail ? 'tool_requirements') OR (
                jsonb_typeof(detail->'tool_requirements')='array'
                AND jsonb_array_length(detail->'tool_requirements')=jsonb_array_length(
                    jsonb_path_query_array(detail,
                    '$.tool_requirements[*] ? (@.origin == "declared" || @.origin == "confirmed" || @.origin == "unverified")')
                )
            )
        )
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_capability_assets IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT FROM workbench_capability_assets a
                CROSS JOIN LATERAL jsonb_array_elements(a.detail->'tool_requirements') r
                WHERE a.kind='skill' AND r->>'origin' IS DISTINCT FROM 'unverified'
            ) THEN
                RAISE EXCEPTION 'Keep the Skill dependency evidence for installed versions';
            END IF;
        END $$
    """)
    op.drop_constraint(
        "skill_dependency_origin", "workbench_capability_assets", type_="check"
    )
    op.execute("""
        WITH mapped AS (
            SELECT a.id, jsonb_agg(r.item - 'origin' ORDER BY r.pos) AS items
              FROM workbench_capability_assets a
              CROSS JOIN LATERAL jsonb_array_elements(a.detail->'tool_requirements')
                  WITH ORDINALITY AS r(item,pos)
             WHERE a.kind='skill'
             GROUP BY a.id
        )
        UPDATE workbench_capability_assets a
           SET detail=jsonb_set(a.detail,'{tool_requirements}',m.items)
          FROM mapped m WHERE m.id=a.id
    """)
