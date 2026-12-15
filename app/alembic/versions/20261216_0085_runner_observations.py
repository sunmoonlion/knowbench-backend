"""Short-lived observations, never command ownership or recovery authority."""

from alembic import op

revision = "20261216_0085"
down_revision = "20261216_0084"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE workbench_runner_observations (
            instance uuid PRIMARY KEY,
            definition text,
            version text,
            observed_at timestamptz NOT NULL,
            valid_until timestamptz NOT NULL,
            successful boolean NOT NULL,
            connections integer NOT NULL CHECK (connections >= 0),
            CHECK (valid_until > observed_at),
            CHECK ((definition IS NULL) = (version IS NULL))
        )
    """)


def downgrade() -> None:
    # Only disposable poll observations. Dispatch and receipts remain untouched.
    op.execute("DROP TABLE workbench_runner_observations")
