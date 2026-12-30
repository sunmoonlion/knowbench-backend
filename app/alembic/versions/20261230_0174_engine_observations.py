"""Include sanitized handshake facts in short-lived process observations."""

from alembic import op

revision = "20261230_0174"
down_revision = "20261230_0173"


def upgrade() -> None:
    # A process still using the old deployment has no handshake evidence here.
    op.execute("""
        ALTER TABLE workbench_runner_observations
          ADD COLUMN engine_revision text,
          ADD COLUMN engine_versions text[],
          ADD COLUMN handshake_at timestamptz,
          ADD COLUMN rejected integer CHECK(rejected>=0),
          ADD COLUMN unidentified integer CHECK(unidentified>=0)
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE workbench_runner_observations DROP COLUMN engine_revision,
        DROP COLUMN engine_versions, DROP COLUMN handshake_at,
        DROP COLUMN rejected, DROP COLUMN unidentified
    """)
