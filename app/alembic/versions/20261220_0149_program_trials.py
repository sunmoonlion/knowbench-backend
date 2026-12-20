"""Program trials use the task ledger without an expert project or a model turn."""

from alembic import op

revision = "20261220_0149"
down_revision = "20261220_0148"


def _scope(enabled):
    models = "'service-answer','mcp-wording','program-assist'"
    independent = models + (",'program-trial'" if enabled else "")
    attempt = f"COALESCE(refs#>>'{{instruction_quote,caller}}','') IN ({models})"
    if enabled:
        attempt += """ OR (refs ? 'program_trial_id' AND refs ? 'capability_call_id'
             AND NOT refs ? 'instruction_quote' AND thread_id IS NULL)"""
    for table, name, rule in (
        (
            "sessions",
            "ck_workbench_sessions_origin",
            f"origin IS NULL OR origin IN ('direct_answer','knowlab-test',{independent})",
        ),
        (
            "sessions",
            "ck_answer_session",
            f"""origin IS NULL OR origin NOT IN ({independent}) OR
             (kind='chat' AND project_id IS NULL AND project_root IS NULL
               AND environment_id IS NULL AND thread_id IS NULL)""",
        ),
        (
            "tasks",
            "ck_workbench_tasks_pack_source",
            f"""(pack_source='builtin' AND pack_snapshot IS NULL AND pack_digest IS NULL)
           OR (pack_source IN ('knowmart','knowlab-test','formal-test','registry-source','formal-expert',{independent})
               AND pack_snapshot IS NOT NULL AND pack_digest IS NOT NULL)""",
        ),
        (
            "tasks",
            "ck_answer_workspace",
            f"""(pack_source IN ({independent}) AND project_id IS NULL AND environment_id IS NULL
              AND project_root IS NULL AND thread_id IS NULL)
           OR (pack_source NOT IN ({independent}) AND environment_id IS NOT NULL AND project_root IS NOT NULL)""",
        ),
        ("attempts", "ck_answer_attempt", f"(environment_id IS NULL) = ({attempt})"),
    ):
        op.drop_constraint(name, "workbench_" + table, type_="check")
        op.create_check_constraint(name, "workbench_" + table, rule)


def upgrade():
    _scope(True)
    op.create_check_constraint(
        "ck_program_trial_approval",
        "workbench_tasks",
        """
        pack_source <> 'program-trial' OR (
            profile_id='program-trial'
            AND (pack_snapshot#>>'{trial,trial_id}') IS NOT DISTINCT FROM idempotency_key
            AND (pack_snapshot#>>'{source,kind}') IS NOT DISTINCT FROM 'script'
            AND jsonb_typeof(pack_snapshot->'trial') IS NOT DISTINCT FROM 'object'
        )""",
    )
    op.execute("""
        CREATE INDEX ix_program_trial_history ON workbench_tasks
        (owner_actor_id, (pack_snapshot#>>'{source,source_id}'), (pack_snapshot#>>'{source,version}'),
         created_at DESC, idempotency_key DESC)
        WHERE pack_source='program-trial'
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM workbench_sessions WHERE origin='program-trial')
               OR EXISTS (SELECT FROM workbench_tasks WHERE pack_source='program-trial') THEN
                RAISE EXCEPTION 'Preserve program trials and their original meters';
            END IF;
        END $$
    """)
    op.drop_index("ix_program_trial_history", table_name="workbench_tasks")
    op.drop_constraint("ck_program_trial_approval", "workbench_tasks", type_="check")
    _scope(False)
