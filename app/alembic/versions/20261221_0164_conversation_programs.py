"""Meter a user-approved program in the originating conversation, without workspace access."""

from alembic import op

revision = "20261221_0164"
down_revision = "20261221_0163"


def _scope(enabled):
    models = "'service-answer','mcp-wording','program-assist','skill-suggest'"
    independent = models + ",'program-trial'"
    attempt = f"COALESCE(refs#>>'{{instruction_quote,caller}}','') IN ({models})"
    attempt += """ OR (refs ? 'program_trial_id' AND refs ? 'capability_call_id'
             AND NOT refs ? 'instruction_quote' AND thread_id IS NULL)"""
    if enabled:
        independent += ",'turn-program'"
        attempt += """ OR (refs ? 'conversation_program_id' AND refs ? 'capability_call_id'
             AND refs->>'conversation_program_id'=refs->>'capability_call_id'
             AND NOT refs ?| array['instruction_quote','program_trial_id'] AND thread_id IS NULL)"""
    for table, name, rule in (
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
        "ck_conversation_program",
        "workbench_tasks",
        """
        pack_source <> 'turn-program' OR (
            profile_id='turn-program'
            AND pack_snapshot#>>'{turn,call_id}' IS NOT DISTINCT FROM idempotency_key
            AND pack_snapshot#>>'{turn,invocation,session_id}' IS NOT DISTINCT FROM session_id::text
            AND pack_snapshot->>'owner' IS NOT DISTINCT FROM owner_actor_id::text
            AND pack_snapshot#>>'{source,kind}' IS NOT DISTINCT FROM 'script'
            AND NOT pack_snapshot ? 'trial'
        )""",
    )


def downgrade():
    op.execute("LOCK TABLE workbench_tasks,workbench_calls IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_tasks WHERE pack_source='turn-program')
        OR EXISTS (SELECT FROM workbench_calls WHERE detail ? 'program_turn') THEN
            RAISE EXCEPTION 'Keep conversation program approvals and execution receipts';
        END IF;
    END $$""")
    op.drop_constraint("ck_conversation_program", "workbench_tasks", type_="check")
    _scope(False)
