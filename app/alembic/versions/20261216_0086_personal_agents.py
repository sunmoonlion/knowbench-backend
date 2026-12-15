"""Personal identity references. No legacy methods, devices or work are imported."""

from alembic import op

revision = "20261216_0086"
down_revision = "20261216_0085"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE workbench_personal_agents (
            agent_id uuid PRIMARY KEY,
            owner_id uuid NOT NULL REFERENCES auth_user(id),
            revision bigint NOT NULL CHECK (revision > 0),
            created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
            updated_at timestamptz NOT NULL DEFAULT statement_timestamp(),
            UNIQUE (owner_id, agent_id)
        )
    """)
    op.execute("""
        CREATE INDEX ix_personal_agents_recent ON workbench_personal_agents
            (owner_id, updated_at DESC, agent_id DESC)
    """)
    op.execute("""
        CREATE TABLE workbench_personal_revisions (
            owner_id uuid NOT NULL,
            agent_id uuid NOT NULL,
            revision bigint NOT NULL CHECK (revision > 0),
            generation bigint NOT NULL CHECK (generation > 0),
            name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 80),
            duty text NOT NULL CHECK (length(btrim(duty)) BETWEEN 1 AND 2000),
            scenes text[] NOT NULL CHECK (scenes <@ ARRAY['chat','work','expert','immediate']),
            state text NOT NULL CHECK (state IN ('configured','disabled','retired')),
            action text NOT NULL CHECK (action IN ('create','copy','edit','disable','restore','retire')),
            operation_id uuid NOT NULL,
            digest bytea NOT NULL CHECK (length(digest) = 32),
            source_id uuid,
            source_revision bigint,
            saved_at timestamptz NOT NULL DEFAULT statement_timestamp(),
            PRIMARY KEY (owner_id, agent_id, revision),
            UNIQUE (owner_id, action, operation_id),
            FOREIGN KEY (owner_id, agent_id) REFERENCES workbench_personal_agents(owner_id, agent_id),
            FOREIGN KEY (owner_id, source_id, source_revision)
                REFERENCES workbench_personal_revisions(owner_id, agent_id, revision),
            CHECK ((action IN ('create','copy')) = (revision = 1)),
            CHECK ((action = 'copy') = (source_id IS NOT NULL)),
            CHECK ((source_id IS NULL) = (source_revision IS NULL)),
            CHECK (source_id <> agent_id)
        )
    """)
    op.execute("""
        ALTER TABLE workbench_personal_agents ADD CONSTRAINT fk_personal_current
            FOREIGN KEY (owner_id, agent_id, revision)
            REFERENCES workbench_personal_revisions(owner_id, agent_id, revision)
            DEFERRABLE INITIALLY DEFERRED
    """)
    op.execute("""
        CREATE TABLE workbench_personal_notices (
            owner_id uuid NOT NULL,
            agent_id uuid NOT NULL,
            revision bigint NOT NULL,
            delivered_at timestamptz,
            PRIMARY KEY (owner_id, agent_id, revision),
            FOREIGN KEY (owner_id, agent_id, revision)
                REFERENCES workbench_personal_revisions(owner_id, agent_id, revision)
        )
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE workbench_personal_agents IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM workbench_personal_agents) THEN
                RAISE EXCEPTION 'Preserve personal identities and audit history';
            END IF;
        END $$
    """)
    op.drop_table("workbench_personal_notices")
    op.drop_constraint("fk_personal_current", "workbench_personal_agents")
    op.drop_table("workbench_personal_revisions")
    op.drop_table("workbench_personal_agents")
