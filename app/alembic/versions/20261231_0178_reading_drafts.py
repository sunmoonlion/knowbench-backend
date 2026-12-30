"""A source reference can prepare one destination, never a dispatched turn."""

import sqlalchemy as sa

from alembic import op

revision = "20261231_0178"
down_revision = "20261231_0177"


def upgrade() -> None:
    op.execute("""CREATE TABLE workbench_reading_drafts (
       reference uuid PRIMARY KEY, actor_id uuid NOT NULL,
       draft jsonb NOT NULL, source_digest text NOT NULL,
       expires_at timestamptz NOT NULL
    )""")
    op.create_index(
        "ix_reading_draft_expiry", "workbench_reading_drafts", ["expires_at"]
    )


def downgrade() -> None:
    op.execute("LOCK TABLE workbench_reading_drafts IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS(SELECT FROM workbench_reading_drafts WHERE expires_at>clock_timestamp())"
        )
    ):
        raise RuntimeError("Preserve active reading drafts")
    op.drop_table("workbench_reading_drafts")
