"""Use the recorded submission, command and claim identities for every user turn."""

from alembic import op

revision = "20261216_0096"
down_revision = "20261216_0095"


def upgrade() -> None:
    op.drop_column("workbench_turn_requests", "tracks_claims")
    op.drop_index("ix_workbench_turn_command", table_name="workbench_commands")
    op.drop_index("ix_user_turn_command_history", table_name="workbench_commands")
    op.drop_index("ix_workbench_turn_request", table_name="workbench_session_events")
    op.drop_index("ix_turn_request_history", table_name="workbench_session_events")
    # Acknowledgements can arrive after dispatch. Locate them within the accepted session.
    op.execute("""CREATE INDEX ix_workbench_turn_ack ON workbench_session_events
        (session_id,(payload->>'request_id'),cursor) WHERE event_type='turn/accepted'""")


def downgrade() -> None:
    op.drop_index("ix_workbench_turn_ack", table_name="workbench_session_events")
    op.execute(
        "ALTER TABLE workbench_turn_requests ADD COLUMN tracks_claims boolean NOT NULL DEFAULT true"
    )
    op.execute("""CREATE INDEX ix_turn_request_history ON workbench_session_events
        ((payload->>'request_id'),session_id) WHERE event_type IN ('turn/requested','turn/accepted')""")
    op.execute("""CREATE INDEX ix_user_turn_command_history ON workbench_commands
        ((payload->>'request_id'),session_id) WHERE kind='turn.start'""")
    op.execute("""CREATE INDEX ix_workbench_turn_request ON workbench_session_events
        (session_id,(payload->>'request_id'),cursor) WHERE event_type='turn/requested'""")
    op.execute("""CREATE INDEX ix_workbench_turn_command ON workbench_commands
        (session_id,(payload->>'request_id')) WHERE kind='turn.start'""")
