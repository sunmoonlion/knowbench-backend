"""Skill suggestions use a bounded model task tied to a single immutable preview."""

from alembic import op

revision = "20261221_0154"
down_revision = "20261221_0153"


def _scope(enabled):
    models = "'service-answer','mcp-wording','program-assist'"
    if enabled:
        models += ",'skill-suggest'"
    independent = models + ",'program-trial'"
    attempt = f"COALESCE(refs#>>'{{instruction_quote,caller}}','') IN ({models})"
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
        "ck_skill_suggestion_approval",
        "workbench_tasks",
        """
        pack_source <> 'skill-suggest' OR (
            profile_id='skill-suggest'
            AND (pack_snapshot#>>'{request,operation_id}') IS NOT DISTINCT FROM idempotency_key
            AND jsonb_typeof(pack_snapshot->'preview_id') IS NOT DISTINCT FROM 'string'
            AND jsonb_typeof(pack_snapshot#>'{request,basis}') IS NOT DISTINCT FROM 'string'
            AND jsonb_typeof(pack_snapshot->'lines') IS NOT DISTINCT FROM 'array'
        )""",
    )
    op.execute("""
        CREATE UNIQUE INDEX uq_skill_suggestion_basis ON workbench_tasks
          (owner_actor_id,(pack_snapshot->>'preview_id'),(pack_snapshot#>>'{request,basis}'))
          WHERE pack_source='skill-suggest'
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM workbench_sessions WHERE origin='skill-suggest')
                OR EXISTS (SELECT FROM workbench_tasks WHERE pack_source='skill-suggest') THEN
                RAISE EXCEPTION 'Preserve approved Skill suggestion requests and usage';
            END IF;
        END $$;
    """)
    op.drop_index("uq_skill_suggestion_basis", table_name="workbench_tasks")
    op.drop_constraint("ck_skill_suggestion_approval", "workbench_tasks", type_="check")
    _scope(False)
