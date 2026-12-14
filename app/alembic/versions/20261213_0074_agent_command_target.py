"""Route each workbench command through the agent assigned to its session."""

from alembic import op

revision = "20261213_0074"
down_revision = "20261128_0073"
branch_labels = None
depends_on = None


def upgrade():
    # Existing sessions belonged to the sole built-in implementation. All future
    # targets must be supplied explicitly by the back end.
    op.execute("""ALTER TABLE workbench_sessions
        ADD COLUMN agent_target text NOT NULL DEFAULT 'knowbench.default'
            CHECK (agent_target <> '')""")
    op.execute("ALTER TABLE workbench_sessions ALTER COLUMN agent_target DROP DEFAULT")
    # No historical command is assigned or replayed. Completed audit rows may
    # predate routing. Require the target on every new command.
    op.execute("ALTER TABLE workbench_commands ADD COLUMN agent_target text")
    op.execute("""ALTER TABLE workbench_commands ADD CONSTRAINT ck_workbench_command_target
        CHECK (agent_target IS NOT NULL AND agent_target <> '') NOT VALID""")
    op.execute("""CREATE INDEX ix_workbench_command_target ON workbench_commands
        (agent_target, sandbox_id, created_at) WHERE status='pending'""")


def downgrade():
    op.drop_column("workbench_commands", "agent_target")
    op.drop_column("workbench_sessions", "agent_target")
