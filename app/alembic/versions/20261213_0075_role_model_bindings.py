"""Pin roles to the owner's model connections, never to secret material."""

from alembic import op

revision = "20261213_0075"
down_revision = "20261213_0074"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""ALTER TABLE workbench_credentials
        ADD COLUMN connection_name text,
        ADD COLUMN model_names text[] NOT NULL DEFAULT '{}'""")
    op.execute("""ALTER TABLE workbench_user_prefs
        ADD COLUMN role_bindings jsonb NOT NULL DEFAULT '{}'
        CHECK (jsonb_typeof(role_bindings) = 'object')""")
    op.execute("""ALTER TABLE workbench_sandboxes
        ADD COLUMN model_credential_id uuid REFERENCES workbench_credentials(id)""")


def downgrade():
    op.drop_column("workbench_sandboxes", "model_credential_id")
    op.drop_column("workbench_user_prefs", "role_bindings")
    op.drop_column("workbench_credentials", "model_names")
    op.drop_column("workbench_credentials", "connection_name")
