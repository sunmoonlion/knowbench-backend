"""An owner's withdrawal identifies one approved read and one decision."""

from alembic import op

revision = "20261216_0099"
down_revision = "20261216_0098"


def upgrade() -> None:
    op.execute("""ALTER TABLE workbench_calls
        ADD COLUMN read_withdrawal_id uuid,
        ADD CONSTRAINT ck_withdrawal_read_scope CHECK (
           (read_withdrawal_id IS NULL AND read_revoked_at IS NULL)
           OR (read_withdrawal_id IS NOT NULL AND read_revoked_at IS NOT NULL
              AND read_scope_key IS NOT NULL AND interaction_id IS NOT NULL AND origin='managed'))""")
    op.execute("""CREATE UNIQUE INDEX uq_read_withdrawal ON workbench_calls (owner_actor_id,read_withdrawal_id)
        WHERE read_withdrawal_id IS NOT NULL""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_calls WHERE read_withdrawal_id IS NOT NULL) THEN
            RAISE EXCEPTION 'Keep read withdrawal receipts. Repair forward';
        END IF;
    END $$""")
    op.drop_index("uq_read_withdrawal", table_name="workbench_calls")
    op.drop_constraint("ck_withdrawal_read_scope", "workbench_calls")
    op.drop_column("workbench_calls", "read_withdrawal_id")
