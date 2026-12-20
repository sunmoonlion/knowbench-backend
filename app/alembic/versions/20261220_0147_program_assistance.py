"""Program assistance uses isolated instruction tasks. Only the author can adopt."""

from alembic import op

revision = "20261220_0147"
down_revision = "20261220_0146"


def _constraints(enabled):
    kinds = "'service-answer','mcp-wording'"
    if enabled:
        kinds += ",'program-assist'"
    cases = (
        (
            "sessions",
            "ck_workbench_sessions_origin",
            f"origin IS NULL OR origin IN ('direct_answer','knowlab-test',{kinds})",
        ),
        (
            "tasks",
            "ck_workbench_tasks_pack_source",
            f"""
            (pack_source='builtin' AND pack_snapshot IS NULL AND pack_digest IS NULL)
            OR (pack_source IN ('knowmart','knowlab-test','formal-test','registry-source','formal-expert',{kinds})
                AND pack_snapshot IS NOT NULL AND pack_digest IS NOT NULL)
        """,
        ),
        (
            "sessions",
            "ck_answer_session",
            f"""
            origin IS NULL OR origin NOT IN ({kinds}) OR
            (kind='chat' AND project_id IS NULL AND project_root IS NULL AND environment_id IS NULL AND thread_id IS NULL)
        """,
        ),
        (
            "tasks",
            "ck_answer_workspace",
            f"""
            (pack_source IN ({kinds}) AND project_id IS NULL AND environment_id IS NULL AND project_root IS NULL AND thread_id IS NULL)
            OR (pack_source NOT IN ({kinds}) AND environment_id IS NOT NULL AND project_root IS NOT NULL)
        """,
        ),
        (
            "attempts",
            "ck_answer_attempt",
            f"""
            (environment_id IS NULL) = (COALESCE(refs#>>'{{instruction_quote,caller}}','') IN ({kinds}))
        """,
        ),
    )
    for table, name, clause in cases:
        op.drop_constraint(name, "workbench_" + table, type_="check")
        op.create_check_constraint(name, "workbench_" + table, clause)


def upgrade():
    _constraints(True)
    op.execute("""
        CREATE UNIQUE INDEX uq_program_assistance_basis ON workbench_tasks
        (owner_actor_id, (pack_snapshot#>>'{request,basis}'))
        WHERE pack_source='program-assist'
    """)
    op.execute("""
        CREATE INDEX ix_program_assistance_history ON workbench_tasks
        (owner_actor_id, (pack_snapshot->>'draft_id'), created_at DESC, id DESC)
        WHERE pack_source='program-assist'
    """)
    op.execute("""
        CREATE TABLE workbench_program_proposal_decisions (
            task_id uuid PRIMARY KEY REFERENCES workbench_tasks(id),
            owner_actor_id uuid NOT NULL,
            draft_id uuid NOT NULL,
            decision_id uuid NOT NULL,
            request_digest text NOT NULL CHECK(request_digest ~ '^[0-9a-f]{64}$'),
            applied_revision integer CHECK(applied_revision > 1),
            decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY (owner_actor_id,draft_id)
                REFERENCES workbench_program_drafts(owner_actor_id,draft_id),
            UNIQUE (owner_actor_id,decision_id),
            UNIQUE (owner_actor_id,draft_id,applied_revision)
        )
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM workbench_sessions WHERE origin='program-assist')
               OR EXISTS (SELECT FROM workbench_tasks WHERE pack_source='program-assist') THEN
                RAISE EXCEPTION 'Preserve approved program assistance and usage';
            END IF;
        END $$
    """)
    op.drop_table("workbench_program_proposal_decisions")
    op.drop_index("ix_program_assistance_history", table_name="workbench_tasks")
    op.drop_index("uq_program_assistance_basis", table_name="workbench_tasks")
    _constraints(False)
