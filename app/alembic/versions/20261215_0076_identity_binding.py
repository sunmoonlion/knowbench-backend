"""Require confirmed identity provenance. Legacy bindings wait for reconciliation."""

import sqlalchemy as sa

from alembic import op

revision = "20261215_0076"
down_revision = "20261213_0075"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE account_binding_evidence (
          actor_id uuid PRIMARY KEY REFERENCES auth_user(id),
          evidence_id uuid UNIQUE NOT NULL, issuer text NOT NULL,
          subject text NOT NULL, organization text NOT NULL,
          surface text NOT NULL CHECK (surface IN ('admin','web')),
          reconciled_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.add_column("auth_user", sa.Column("organization", sa.Text()))
    op.add_column("auth_user", sa.Column("surface", sa.Text()))
    op.add_column(
        "auth_user",
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_check_constraint(
        "verified_binding",
        "auth_user",
        "NOT active OR (organization IS NOT NULL "
        "AND btrim(organization) <> '' AND surface IS NOT NULL "
        "AND surface IN ('web','admin'))",
    )
    op.add_column(
        "auth_user",
        sa.Column("session_epoch", sa.BigInteger(), nullable=False, server_default="1"),
    )
    op.execute("""
        CREATE FUNCTION invalidate_auth_sessions() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.session_epoch := OLD.session_epoch;
            IF ROW(NEW.active, NEW.issuer, NEW.subject, NEW.organization, NEW.surface,
                   NEW.roles, NEW.scopes)
               IS DISTINCT FROM
               ROW(OLD.active, OLD.issuer, OLD.subject, OLD.organization, OLD.surface,
                   OLD.roles, OLD.scopes) THEN
                NEW.session_epoch := OLD.session_epoch + 1;
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER invalidate_auth_sessions BEFORE UPDATE ON auth_user
        FOR EACH ROW EXECUTE FUNCTION invalidate_auth_sessions()
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE account_binding_evidence IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS(SELECT 1 FROM account_binding_evidence)")
    ):
        raise RuntimeError("Restore verified accounts with their evidence")
    op.drop_table("account_binding_evidence")
    op.execute("LOCK TABLE auth_user IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM auth_user)")):
        raise RuntimeError("Restore the snapshot and invalidate all browser sessions")
    op.execute("DROP TRIGGER invalidate_auth_sessions ON auth_user")
    op.execute("DROP FUNCTION invalidate_auth_sessions()")
    op.drop_column("auth_user", "session_epoch")
    op.drop_constraint("verified_binding", "auth_user", type_="check")
    for column in ("active", "surface", "organization"):
        op.drop_column("auth_user", column)
