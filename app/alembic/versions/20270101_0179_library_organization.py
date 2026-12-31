"""A personal library release may create a single inference without a workspace."""

from alembic import op

revision = "20270101_0179"
down_revision = "20261231_0178"


def _scope(enable):
    models = "'service-answer','mcp-wording','program-assist','skill-suggest'"
    if enable:
        models += ",'library-organize'"
    sessions = models + ",'program-trial'"
    detached = sessions + ",'turn-program'"
    attempt = f"""COALESCE(refs#>>'{{instruction_quote,caller}}','') IN ({models})
        OR (refs ? 'program_trial_id' AND refs ? 'capability_call_id'
           AND NOT refs ? 'instruction_quote' AND thread_id IS NULL)
        OR (refs ? 'conversation_program_id' AND refs ? 'capability_call_id'
           AND refs->>'conversation_program_id'=refs->>'capability_call_id'
           AND NOT refs ?| array['instruction_quote','program_trial_id']
           AND thread_id IS NULL)"""
    for table, name, check in (
        (
            "sessions",
            "ck_workbench_sessions_origin",
            f"origin IS NULL OR origin IN ('direct_answer','knowlab-test',{sessions})",
        ),
        (
            "sessions",
            "ck_answer_session",
            f"""
            origin IS NULL OR origin NOT IN ({sessions}) OR
            (kind='chat' AND project_id IS NULL AND project_root IS NULL
             AND environment_id IS NULL AND thread_id IS NULL)""",
        ),
        (
            "tasks",
            "ck_workbench_tasks_pack_source",
            f"""
            (pack_source='builtin' AND pack_snapshot IS NULL AND pack_digest IS NULL)
            OR (pack_source IN ('knowmart','knowlab-test','formal-test',
                'registry-source','formal-expert',{detached})
                AND pack_snapshot IS NOT NULL AND pack_digest IS NOT NULL)""",
        ),
        (
            "tasks",
            "ck_answer_workspace",
            f"""
            (pack_source IN ({detached}) AND project_id IS NULL
             AND environment_id IS NULL AND project_root IS NULL AND thread_id IS NULL)
            OR (pack_source NOT IN ({detached}) AND environment_id IS NOT NULL
               AND project_root IS NOT NULL)""",
        ),
        ("attempts", "ck_answer_attempt", f"(environment_id IS NULL) = ({attempt})"),
    ):
        op.drop_constraint(name, "workbench_" + table, type_="check")
        op.create_check_constraint(name, "workbench_" + table, check)


def upgrade():
    _scope(True)
    op.create_check_constraint(
        "ck_library_release",
        "workbench_tasks",
        """
        pack_source <> 'library-organize' OR (
            profile_id='library-organize'
            AND pack_snapshot#>>'{request,operation_id}'
                IS NOT DISTINCT FROM idempotency_key
            AND pack_snapshot->>'owner' IS NOT DISTINCT FROM owner_actor_id::text
            AND jsonb_typeof(pack_snapshot#>'{request,pin}') IS NOT DISTINCT FROM 'object'
            AND jsonb_typeof(pack_snapshot#>'{request,approval}')
                IS NOT DISTINCT FROM 'string'
        )""",
    )
    op.execute("""
        CREATE UNIQUE INDEX uq_organization_operation ON workbench_tasks(idempotency_key)
        WHERE pack_source='library-organize'
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_sessions,workbench_tasks IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_sessions WHERE origin='library-organize')
           OR EXISTS (SELECT FROM workbench_tasks WHERE pack_source='library-organize')
        THEN RAISE EXCEPTION 'Keep library release receipts and costs';
        END IF;
    END $$""")
    op.drop_index("uq_organization_operation", table_name="workbench_tasks")
    op.drop_constraint("ck_library_release", "workbench_tasks", type_="check")
    _scope(False)
