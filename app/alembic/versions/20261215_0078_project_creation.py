"""Create a project independently of any directory or machine."""

import sqlalchemy as sa

from alembic import op

revision = "20261215_0078"
down_revision = "20261215_0077"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE workbench_sessions
            DROP CONSTRAINT ck_workbench_sessions_project_has_directory,
            ADD CONSTRAINT ck_workbench_sessions_project_scope CHECK (
                project_id IS NULL OR (environment_id IS NOT NULL AND project_root IS NOT NULL)
                OR (kind='chat' AND environment_id IS NULL AND project_root IS NULL))
    """)
    op.execute("""
        ALTER TABLE workbench_projects
            ALTER COLUMN environment_id DROP NOT NULL,
            ALTER COLUMN workspace_root DROP NOT NULL,
            ALTER COLUMN path DROP NOT NULL,
            ADD COLUMN creation_request_id uuid,
            ADD COLUMN creation_digest varchar(64),
            ADD COLUMN directory_verified_at timestamptz,
            ADD CONSTRAINT uq_project_creation UNIQUE (owner_actor_id, creation_request_id),
            ADD CONSTRAINT ck_project_creation CHECK (
                (creation_request_id IS NULL) = (creation_digest IS NULL)),
            ADD CONSTRAINT ck_project_binding CHECK (
                (environment_id IS NOT NULL AND workspace_root IS NOT NULL AND path IS NOT NULL)
                OR (environment_id IS NULL AND workspace_root IS NULL AND path IS NULL
                    AND directory_verified_at IS NULL AND creation_request_id IS NOT NULL
                    AND purpose='user'))
    """)


def downgrade() -> None:
    op.execute(
        "LOCK TABLE workbench_sessions, workbench_projects IN ACCESS EXCLUSIVE MODE"
    )
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS (SELECT 1 FROM workbench_sessions
                       WHERE project_id IS NOT NULL AND environment_id IS NULL)
    """)
    ):
        raise RuntimeError(
            "A project chat has no directory. Preserve its original scope"
        )
    op.execute("""
        ALTER TABLE workbench_sessions
            DROP CONSTRAINT ck_workbench_sessions_project_scope,
            ADD CONSTRAINT ck_workbench_sessions_project_has_directory CHECK (
                project_id IS NULL OR (environment_id IS NOT NULL AND project_root IS NOT NULL))
    """)
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS (SELECT 1 FROM workbench_projects
                       WHERE creation_request_id IS NOT NULL OR directory_verified_at IS NOT NULL)
    """)
    ):
        raise RuntimeError(
            "Keep project identities and directory evidence with their requests"
        )
    op.execute("""
        ALTER TABLE workbench_projects
            DROP CONSTRAINT ck_project_binding,
            DROP CONSTRAINT ck_project_creation,
            DROP CONSTRAINT uq_project_creation,
            DROP COLUMN directory_verified_at,
            DROP COLUMN creation_digest,
            DROP COLUMN creation_request_id,
            ALTER COLUMN environment_id SET NOT NULL,
            ALTER COLUMN workspace_root SET NOT NULL,
            ALTER COLUMN path SET NOT NULL
    """)
