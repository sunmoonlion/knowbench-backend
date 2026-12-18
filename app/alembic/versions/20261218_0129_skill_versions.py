"""Track current editions separately from immutable Skill references."""

from alembic import op

revision = "20261218_0129"
down_revision = "20261218_0128"


def upgrade():
    op.execute("LOCK TABLE workbench_capability_assets IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        CREATE TABLE workbench_skill_versions (
            asset_id uuid PRIMARY KEY REFERENCES workbench_capability_assets(id),
            installation_id uuid NOT NULL REFERENCES workbench_capability_assets(id),
            UNIQUE(installation_id,asset_id)
        )
    """)
    op.execute("""
        CREATE TABLE workbench_skill_installations (
            id uuid PRIMARY KEY,
            current_id uuid NOT NULL,
            revision bigint NOT NULL DEFAULT 1 CHECK (revision>0),
            source_url text,
            updated_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (id,current_id) REFERENCES workbench_skill_versions(installation_id,asset_id)
        )
    """)
    # No proof two old imports shared a lifecycle. Keep every pin, removal
    # and duplicate name independent. Do not infer a mutable branch from a SHA.
    op.execute("""
        INSERT INTO workbench_skill_versions(asset_id,installation_id)
        SELECT id,id FROM workbench_capability_assets WHERE kind='skill'
    """)
    op.execute("""
        INSERT INTO workbench_skill_installations(id,current_id,updated_at)
        SELECT id,id,updated_at FROM workbench_capability_assets WHERE kind='skill'
    """)
    op.execute("""
        CREATE TABLE workbench_skill_decisions (
            installation_id uuid NOT NULL,
            revision bigint NOT NULL CHECK(revision>1),
            operation_id uuid NOT NULL,
            owner_actor_id uuid NOT NULL,
            action text NOT NULL CHECK (action IN ('switch','enable','disable','remove')),
            previous_id uuid NOT NULL,
            asset_id uuid NOT NULL,
            proof text NOT NULL,
            evidence jsonb NOT NULL,
            changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (installation_id,revision),
            UNIQUE (owner_actor_id,operation_id),
            FOREIGN KEY (installation_id,previous_id) REFERENCES workbench_skill_versions(installation_id,asset_id),
            FOREIGN KEY (installation_id,asset_id) REFERENCES workbench_skill_versions(installation_id,asset_id)
        )
    """)


def downgrade():
    op.execute(
        "LOCK TABLE workbench_skill_installations,workbench_skill_decisions,workbench_skill_versions IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_skill_decisions)
            OR EXISTS (SELECT FROM workbench_skill_versions WHERE installation_id<>asset_id)
            OR EXISTS (SELECT FROM workbench_skill_installations WHERE source_url IS NOT NULL)
        THEN RAISE EXCEPTION 'Preserve Skill versions and decisions';
        END IF;
    END $$""")
    op.drop_table("workbench_skill_decisions")
    op.drop_table("workbench_skill_installations")
    op.drop_table("workbench_skill_versions")
