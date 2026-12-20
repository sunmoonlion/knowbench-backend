"""Use the protected single-turn ledger for MCP descriptions, without a workspace."""

from alembic import op

revision = "20261219_0133"
down_revision = "20261219_0132"


def _constraints(enabled):
    kinds = "'service-answer','mcp-wording'" if enabled else "'service-answer'"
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
        CREATE UNIQUE INDEX mcp_wording_per_origin ON workbench_tasks
        ((pack_snapshot->>'scope')) WHERE pack_source='mcp-wording'
    """)
    op.execute("""
        CREATE INDEX mcp_wording_history ON workbench_tasks
        (owner_actor_id,(pack_snapshot->>'account'),(pack_snapshot#>>'{request,descriptor_digest}'),created_at DESC,id DESC)
        WHERE pack_source='mcp-wording'
    """)
    op.execute("""
        CREATE INDEX mcp_wording_budget ON workbench_tasks
        ((pack_snapshot->>'grant_id')) WHERE pack_source='mcp-wording' AND pack_snapshot->>'grant_id' IS NOT NULL
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
            LOCK TABLE workbench_sessions,workbench_tasks IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT FROM workbench_sessions WHERE origin='mcp-wording')
               OR EXISTS (SELECT FROM workbench_tasks WHERE pack_source='mcp-wording') THEN
                RAISE EXCEPTION 'Keep MCP wording turns and original charges';
            END IF;
        END $$
    """)
    op.drop_index("mcp_wording_history", table_name="workbench_tasks")
    op.drop_index("mcp_wording_budget", table_name="workbench_tasks")
    op.drop_index("mcp_wording_per_origin", table_name="workbench_tasks")
    _constraints(False)
