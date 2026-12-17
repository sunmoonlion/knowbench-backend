"""A KnowService question uses no project, local machine or file authority."""

from alembic import op

revision = "20261218_0108"
down_revision = "20261218_0107"


def _sources(enabled):
    sources = (
        "'knowmart','knowlab-test','formal-test','registry-source','formal-expert'"
    )
    origins = "'direct_answer','knowlab-test'"
    if enabled:
        sources += ",'service-answer'"
        origins += ",'service-answer'"
    for table, field, rule in (
        (
            "workbench_tasks",
            "pack_source",
            "(pack_source = 'builtin' and pack_snapshot is null and pack_digest is null)"
            f" or (pack_source in ({sources}) and pack_snapshot is not null and pack_digest is not null)",
        ),
        ("workbench_sessions", "origin", f"origin is null or origin in ({origins})"),
    ):
        name = f"ck_{table}_{field}"
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, rule)


def _workspace(optional):
    for table, field in (
        ("workbench_tasks", "environment_id"),
        ("workbench_tasks", "project_root"),
        ("workbench_attempts", "environment_id"),
    ):
        op.alter_column(table, field, nullable=optional)


def upgrade():
    _sources(True)
    op.create_check_constraint(
        "ck_answer_session",
        "workbench_sessions",
        "origin is distinct from 'service-answer' or (kind='chat' and project_id is null and project_root is null and environment_id is null and thread_id is null)",
    )
    op.create_check_constraint(
        "ck_answer_workspace",
        "workbench_tasks",
        "(pack_source='service-answer' and project_id is null and environment_id is null and project_root is null and thread_id is null)"
        " or (pack_source<>'service-answer' and environment_id is not null and project_root is not null)",
    )
    op.create_check_constraint(
        "ck_answer_attempt",
        "workbench_attempts",
        "(environment_id is null) = (coalesce(refs#>>'{instruction_quote,caller}','')='service-answer')",
    )
    _workspace(True)


def downgrade():
    # Existing receipts and pending calls must not be discarded on rollback.
    op.execute("""
        DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_sessions WHERE origin='service-answer') OR
           EXISTS (SELECT FROM workbench_tasks WHERE pack_source='service-answer') THEN
          RAISE EXCEPTION 'Retain the original service answer ledger';
        END IF;
        END $$;
    """)
    _workspace(False)
    for table, name in (
        ("workbench_tasks", "workspace"),
        ("workbench_attempts", "attempt"),
        ("workbench_sessions", "session"),
    ):
        op.drop_constraint("ck_answer_" + name, table, type_="check")
    _sources(False)
