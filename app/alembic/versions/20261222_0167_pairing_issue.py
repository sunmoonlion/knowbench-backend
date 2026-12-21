"""Record an accepted pairing before contacting the relay."""

from alembic import op

revision = "20261222_0167"
down_revision = "20261221_0166"

_TABLE = "workbench_agent_pairings"
_CHECK = "ck_workbench_agent_pairing_status"
_ORIGINAL = (
    "status in ('pending','approved','delivered','denied','cancelled','expired')"
)


def upgrade():
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.create_check_constraint(
        _CHECK,
        _TABLE,
        f"""{_ORIGINAL} OR (
            status in ('issuing','unconfirmed') AND owner_actor_id IS NOT NULL
            AND decided_at IS NOT NULL AND token_ciphertext IS NULL
        )""",
    )


def downgrade():
    # Adding the old check must fail atomically if a decision would be lost.
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.create_check_constraint(_CHECK, _TABLE, _ORIGINAL)
