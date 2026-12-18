"""Private, short-lived previews and durable import receipts."""

from alembic import op

revision = "20261218_0128"
down_revision = "20261218_0127"


def upgrade():
    # A private binding must not turn into a portable grant. Fail the migration
    # before changing anything if its original endpoint cannot be proved.
    op.execute("LOCK TABLE workbench_capability_assets IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        CREATE TEMP TABLE skill_bound_tools ON COMMIT DROP AS
        SELECT a.id AS skill, binding.ordinal, matched.requirement, count(matched.requirement)
               OVER (PARTITION BY a.id, binding.ordinal) AS matches
        FROM workbench_capability_assets a
        CROSS JOIN LATERAL jsonb_array_elements_text(a.detail->'dependencies')
             WITH ORDINALITY binding(key,ordinal)
        LEFT JOIN LATERAL (
            SELECT jsonb_build_object('connection_id', c.id, 'url', c.detail->>'url',
                                      'name', t->>'name') AS requirement
            FROM workbench_capability_assets c
            CROSS JOIN LATERAL jsonb_array_elements(c.detail->'tools') t
            WHERE c.owner_actor_id=a.owner_actor_id AND c.kind='connection'
              AND c.detail->>'url' LIKE 'https://%' AND t->>'name' <> ''
              AND binding.key='c_'||replace(c.id::text,'-','')||'_'
                  ||left(encode(sha256(convert_to(t->>'name','UTF8')), 'hex'),16)
        ) matched ON true WHERE a.kind='skill'
    """)
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM skill_bound_tools WHERE matches<>1)
        THEN RAISE EXCEPTION 'Review unresolved private Skill dependencies before migration';
        END IF;
    END $$""")
    op.execute("""
        UPDATE workbench_capability_assets a SET detail=
            (a.detail - 'dependencies') || jsonb_build_object('tool_requirements',
                coalesce(a.detail->'tool_requirements','[]'::jsonb) ||
                coalesce((SELECT jsonb_agg(requirement ORDER BY ordinal)
                          FROM skill_bound_tools b WHERE b.skill=a.id),'[]'::jsonb))
        WHERE kind='skill' AND detail ? 'dependencies'
    """)
    op.execute("DROP TABLE pg_temp.skill_bound_tools")
    # Earlier migrations may have inserted account rows in this transaction.
    # Drain only this FK pair before altering the referenced table.
    op.execute(
        "SET CONSTRAINTS account_credential_identity, account_credential_owner IMMEDIATE"
    )
    op.execute("""ALTER TABLE workbench_capability_assets ADD CONSTRAINT skill_portable_dependencies
                  CHECK (kind<>'skill' OR NOT (detail ? 'dependencies'))""")
    op.execute(
        "SET CONSTRAINTS account_credential_identity, account_credential_owner DEFERRED"
    )
    op.execute("""
        CREATE TABLE workbench_skill_imports (
            owner_actor_id uuid NOT NULL,
            preview_id uuid NOT NULL,
            source_digest text,
            preview jsonb,
            expires_at timestamptz NOT NULL DEFAULT now() + interval '30 minutes',
            operation_id uuid,
            confirmation_digest text,
            asset_id uuid REFERENCES workbench_capability_assets(id),
            installed_at timestamptz,
            PRIMARY KEY (owner_actor_id, preview_id),
            UNIQUE (owner_actor_id, operation_id),
            CHECK ((operation_id IS NULL AND confirmation_digest IS NULL
                     AND asset_id IS NULL AND installed_at IS NULL)
                OR (preview IS NULL AND operation_id IS NOT NULL AND confirmation_digest IS NOT NULL
                    AND asset_id IS NOT NULL AND installed_at IS NOT NULL)),
            CHECK (preview IS NULL OR source_digest IS NOT NULL)
        )
    """)
    op.execute("""CREATE INDEX ix_skill_imports_expiry ON workbench_skill_imports(expires_at)
                  WHERE operation_id IS NULL""")


def downgrade():
    op.execute("LOCK TABLE workbench_skill_imports IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_skill_imports WHERE operation_id IS NOT NULL)
        THEN RAISE EXCEPTION 'Keep confirmed Skill import receipts';
        END IF;
    END $$""")
    op.drop_table("workbench_skill_imports")
    op.execute(
        "ALTER TABLE workbench_capability_assets DROP CONSTRAINT skill_portable_dependencies"
    )
    op.execute("""
        UPDATE workbench_capability_assets a SET detail=
            (a.detail - 'tool_requirements') || jsonb_build_object(
                'dependencies', coalesce((
                    SELECT jsonb_agg('c_'||replace(t->>'connection_id','-','')||'_'
                        ||left(encode(sha256(convert_to(t->>'name','UTF8')),'hex'),16) ORDER BY ord)
                    FROM jsonb_array_elements(a.detail->'tool_requirements') WITH ORDINALITY x(t,ord)
                    WHERE t ? 'connection_id'),'[]'::jsonb),
                'tool_requirements', coalesce((
                    SELECT jsonb_agg(t ORDER BY ord)
                    FROM jsonb_array_elements(a.detail->'tool_requirements') WITH ORDINALITY x(t,ord)
                    WHERE NOT (t ? 'connection_id')),'[]'::jsonb))
        WHERE a.kind='skill'
    """)
