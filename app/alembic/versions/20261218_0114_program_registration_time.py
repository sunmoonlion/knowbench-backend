"""Date future program versions without inventing a date for existing rows."""

from alembic import op

revision = "20261218_0114"
down_revision = "20261218_0113"


def upgrade():
    op.execute(
        "ALTER TABLE workbench_registry_sources ADD COLUMN registered_at timestamptz"
    )
    op.execute(
        "ALTER TABLE workbench_registry_sources ALTER COLUMN registered_at SET DEFAULT now()"
    )


def downgrade():
    op.execute("ALTER TABLE workbench_registry_sources DROP COLUMN registered_at")
