"""Responsibility assignments and draft references. No inferred grants or targets."""

from alembic import op

revision = "20261216_0088"
down_revision = "20261216_0087"


def upgrade() -> None:
    # Only confirmed appointments from the responsible application belong here.
    # A role, a runtime issue and a private agent never seed an appointment.
    op.execute("""
        CREATE TABLE workbench_special_assignments (
            assignment_id uuid PRIMARY KEY,
            app text NOT NULL CHECK (app ~ '^[a-z][a-z0-9-]{0,62}$'),
            business_id uuid NOT NULL,
            business_name text NOT NULL CHECK (length(btrim(business_name)) BETWEEN 1 AND 120),
            responsible uuid NOT NULL REFERENCES auth_user(id),
            epoch bigint NOT NULL CHECK (epoch > 0),
            issuer text NOT NULL,
            subject text NOT NULL,
            policy text NOT NULL,
            approval_id uuid NOT NULL,
            clearance_id uuid NOT NULL,
            valid_from timestamptz NOT NULL,
            valid_until timestamptz NOT NULL CHECK (valid_until > valid_from),
            withdrawn_at timestamptz,
            UNIQUE (app,approval_id),
            UNIQUE (assignment_id,app,business_id,responsible)
        )
    """)
    op.execute("""
        CREATE INDEX special_staff ON workbench_special_assignments(responsible,valid_until)
            WHERE withdrawn_at IS NULL
    """)
    op.execute("""
        CREATE TABLE workbench_special_agents (
            agent_id uuid PRIMARY KEY,
            app text NOT NULL,
            business_id uuid NOT NULL,
            revision bigint NOT NULL CHECK (revision > 0),
            updated_at timestamptz NOT NULL,
            UNIQUE (agent_id,app,business_id)
        )
    """)
    op.execute("""
        CREATE INDEX special_app_page ON workbench_special_agents
            (app,business_id,updated_at DESC,agent_id DESC)
    """)
    op.execute("""
        CREATE TABLE workbench_special_revisions (
            agent_id uuid NOT NULL,
            app text NOT NULL,
            business_id uuid NOT NULL,
            revision bigint NOT NULL CHECK (revision > 0),
            assignment_id uuid NOT NULL,
            operator_id uuid NOT NULL,
            action text NOT NULL CHECK (action IN ('create','copy','edit')),
            operation_id uuid NOT NULL,
            digest bytea NOT NULL CHECK (octet_length(digest)=32),
            source_id uuid,
            source_revision bigint,
            profile jsonb NOT NULL,
            saved_at timestamptz NOT NULL,
            PRIMARY KEY (agent_id,revision),
            UNIQUE (operator_id,operation_id),
            FOREIGN KEY (agent_id,app,business_id)
                REFERENCES workbench_special_agents(agent_id,app,business_id),
            FOREIGN KEY (assignment_id,app,business_id,operator_id)
                REFERENCES workbench_special_assignments(assignment_id,app,business_id,responsible),
            FOREIGN KEY (source_id,source_revision)
                REFERENCES workbench_special_revisions(agent_id,revision) MATCH FULL,
            CHECK ((action='copy')=(source_id IS NOT NULL))
        )
    """)
    op.execute("""
        ALTER TABLE workbench_special_agents ADD CONSTRAINT special_tip
            FOREIGN KEY (agent_id,revision) REFERENCES workbench_special_revisions
            DEFERRABLE INITIALLY DEFERRED
    """)
    op.execute("""
        CREATE TABLE workbench_special_notices (
            agent_id uuid NOT NULL,
            revision bigint NOT NULL,
            delivered_at timestamptz,
            PRIMARY KEY (agent_id,revision),
            FOREIGN KEY (agent_id,revision) REFERENCES workbench_special_revisions
        )
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE workbench_special_assignments,workbench_special_agents,
            workbench_special_revisions,workbench_special_notices IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM workbench_special_assignments)
                OR EXISTS (SELECT FROM workbench_special_agents) THEN
                RAISE EXCEPTION 'Keep special assignments, identities and receipts';
            END IF;
        END $$
    """)
    op.drop_table("workbench_special_notices")
    op.drop_constraint("special_tip", "workbench_special_agents")
    op.drop_table("workbench_special_revisions")
    op.drop_table("workbench_special_agents")
    op.drop_table("workbench_special_assignments")
