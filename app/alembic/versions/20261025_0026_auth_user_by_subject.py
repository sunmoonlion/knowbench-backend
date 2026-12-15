"""An ambiguous historical subject requires manual verification before upgrade."""

import sqlalchemy as sa

from alembic import op

revision = "20261025_0026"
down_revision = "20261023_0025"


def upgrade() -> None:
    op.execute("LOCK TABLE auth_user IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM auth_user "
            "GROUP BY subject HAVING count(*) > 1)"
        )
    ):
        raise RuntimeError(
            "Conflicting subject bindings require verified reconciliation"
        )
    op.create_unique_constraint("uq_auth_user_subject", "auth_user", ["subject"])
    op.drop_constraint("uq_auth_user_issuer_subject", "auth_user", type_="unique")


def downgrade() -> None:
    op.create_unique_constraint(
        "uq_auth_user_issuer_subject", "auth_user", ["issuer", "subject"]
    )
    op.drop_constraint("uq_auth_user_subject", "auth_user", type_="unique")
