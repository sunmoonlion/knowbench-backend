"""Keep proof of a trial without retaining the payload, credentials or answer tokens."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.workbench.script_usage import meter_matches
from app.domain.workbench.errors import TestCleanupPending
from app.infrastructure.workbench.script_holds import SCRIPT_METERS

# Keep both the live tree and the case outputs if external delivery, cost, or
# investigation depends on them. A single blocked run doesn't hold up the others.
_HOLD = """
SELECT EXISTS(
    SELECT FROM workbench_calls c WHERE c.session_id=:sid AND c.kind='tool'
        AND (c.status IN ('pending_dispatch','dispatching','unknown') OR c.receipt_problem IS NOT NULL
             OR jsonb_exists(c.detail,'script_cleanup_pending'))
    UNION ALL SELECT FROM workbench_external_checks e JOIN workbench_calls c ON c.id=e.call_id
        WHERE c.session_id=:sid AND e.status!='confirmed'
    UNION ALL SELECT FROM workbench_attempts a WHERE a.session_id=:sid
        AND (a.refs ? 'usage_pending' OR a.refs#>>'{instruction_unit,pending}'='true')
    UNION ALL SELECT FROM workbench_budget_ledger h JOIN workbench_tasks t ON t.id=h.task_id
        WHERE t.session_id=:sid AND h.entry='reserve' AND h.script_call_id IS NOT NULL
        AND NOT EXISTS(SELECT FROM workbench_calls c WHERE c.id=h.script_call_id
            AND c.session_id=t.session_id AND c.task_id=t.id AND c.owner_actor_id=t.owner_actor_id)
    UNION ALL SELECT FROM workbench_approval_log p WHERE p.session_id=:sid
        AND ((p.dispatch_at IS NOT NULL AND p.resolved_at IS NULL) OR p.outcome='unknown')
    UNION ALL SELECT FROM runtime_issue i LEFT JOIN workbench_tasks t ON t.id=i.task_id
        WHERE t.session_id=:sid OR i.source_session=:sid
    UNION ALL SELECT FROM workbench_turn_requests WHERE session_id=:sid
)
"""

# Explicit column lists only. The case row retains the run/case reference after
# its ephemeral session_id and task_id have been cleared.
_SEAL = """
UPDATE workbench_test_cases tc SET retained_receipt=jsonb_build_object(
    'sealed_at',statement_timestamp(),'session_id',s.id,'owner_actor_id',s.owner_actor_id,'project_id',s.project_id,
    'task_id',tc.task_id,'agent',s.agent_target,
    'calls',ARRAY(SELECT jsonb_strip_nulls(to_jsonb(x)) FROM (
        SELECT c.id,c.kind,c.origin,c.task_id,c.attempt_id,c.parent_call_id,c.interaction_id,
            c.source_asset_id,c.connection_id,c.registration_id,c.registration_digest,
            c.digest,c.status,c.created_at,c.updated_at,c.read_scope_until,c.read_revoked_at,c.read_withdrawal_id,
            c.detail->>'execution_kind' AS execution_kind,c.detail->>'revision' AS revision,
            c.detail#>>'{tool,name}' AS entry,c.detail->>'read_approval_id' AS read_approval_id,
            c.detail#>>'{operation,effect}' AS effect,
            encode(sha256(convert_to(coalesce(c.detail->'result',c.detail->'response')::text,'UTF8')),'hex') AS result_digest
        FROM workbench_calls c WHERE c.session_id=s.id ORDER BY c.created_at,c.id) x),
    'authorizations',ARRAY(SELECT to_jsonb(x) FROM (
        SELECT call_id,revision,confirmed_at,updated_at,document->>'revoked' AS revoked,
            document->>'expires_at' AS expires_at,encode(sha256(convert_to(document::text,'UTF8')),'hex') AS digest
        FROM workbench_method_authorizations WHERE session_id=s.id ORDER BY call_id) x),
    'decisions',ARRAY(SELECT to_jsonb(x) FROM (
        SELECT d.operation_id,d.actor_id,d.revision,d.request_digest,d.decided_at,
            d.receipt->>'action' AS action,d.receipt->>'request_id' AS request_id
        FROM workbench_task_resource_decisions d WHERE d.task_id=tc.task_id ORDER BY d.revision) x),
    'approvals',ARRAY(SELECT to_jsonb(x) FROM (
        SELECT id,kind,subject_digest,attempt_id,status,consumed_at,expires_at,responded_by,
            CASE WHEN response->>'decision' IN ('accept','accept_read_scope','decline') THEN response->>'decision' END AS decision
        FROM workbench_interactions WHERE session_id=s.id AND kind='tool_approval' ORDER BY id) x),
    'native',ARRAY(SELECT to_jsonb(x) FROM (
        SELECT id,interaction_id,step_id,decision,created_at,dispatch_at,sent_at,resolved_at,outcome,outcome_at
        FROM workbench_approval_log WHERE session_id=s.id ORDER BY id) x),
    'attempts',ARRAY(SELECT to_jsonb(x) FROM (
        SELECT id,step_id,step_version,role,model,model_provider,status,started_at,ended_at
        FROM workbench_attempts WHERE session_id=s.id ORDER BY id) x),
    'reads',ARRAY(SELECT to_jsonb(x) FROM (
        SELECT id,task_id,attempt_id,created_at,payload->>'skill_id' AS skill_id,payload->>'version' AS version,
            payload->>'digest' AS digest,payload->>'sha256' AS file_digest
        FROM workbench_session_events WHERE session_id=s.id AND event_type='capability/skill_read' ORDER BY id) x),
    'fees',ARRAY(SELECT to_jsonb(x) FROM (
        SELECT id,attempt_id,entry,amount,tokens,script_call_id,model_turn_id,created_at,
            encode(sha256(convert_to(script_evidence::text,'UTF8')),'hex') AS evidence_digest
        FROM workbench_budget_ledger WHERE task_id=tc.task_id ORDER BY id) x),
    'checks',ARRAY(SELECT to_jsonb(x) FROM (
        SELECT e.id,e.call_id,e.action,e.status,e.created_at FROM workbench_external_checks e
        JOIN workbench_calls c ON c.id=e.call_id WHERE c.session_id=s.id ORDER BY e.id) x)
)
FROM workbench_sessions s WHERE tc.session_id=s.id AND s.id=:sid AND s.origin='knowlab-test'
    AND tc.run_id=:run AND tc.retained_receipt IS NULL AND tc.project_id=s.project_id
    AND EXISTS(SELECT FROM workbench_projects p
        JOIN auth_user u ON u.id=p.owner_actor_id
        JOIN workbench_test_runs r ON r.owner_subject=u.subject
        WHERE r.run_id=tc.run_id AND p.id=s.project_id AND p.owner_actor_id=s.owner_actor_id
        AND p.purpose='knowlab-test')
    AND NOT EXISTS(SELECT FROM workbench_test_cases other WHERE other.session_id=s.id
        AND (other.run_id,other.case_id)<>(tc.run_id,tc.case_id))
    AND NOT EXISTS(SELECT FROM workbench_tasks t WHERE t.session_id=s.id
        AND (t.id IS DISTINCT FROM tc.task_id OR t.owner_actor_id<>s.owner_actor_id))
    AND (tc.task_id IS NULL OR EXISTS(SELECT FROM workbench_tasks WHERE id=tc.task_id AND session_id=s.id))
RETURNING tc.case_id
"""


async def _seal_trial(session: AsyncSession, run_id: str, session_id: str) -> None:
    params = {"sid": session_id, "run": run_id}
    for table, where in (
        ("workbench_tasks", "session_id"),
        ("workbench_sessions", "id"),
        ("workbench_calls", "session_id"),
    ):
        await session.execute(
            text(f"select id from {table} where {where}=:sid order by id for update"),
            params,
        )
    if await session.scalar(text(_HOLD), params):
        raise TestCleanupPending("Outstanding trial receipts, usage or case review")
    # Settlement still needs the original call and its ledger. A local debit
    # alone cannot authorize removal, even after a successful trial.
    meters = await session.execute(
        text(
            SCRIPT_METERS
            + """
            WHERE c.session_id=:sid AND
              (h.id IS NOT NULL OR d.id IS NOT NULL OR f.reference IS NOT NULL)
        """
        ),
        params,
    )
    if any(not meter_matches(dict(row)) for row in meters.mappings()):
        raise TestCleanupPending("Outstanding program usage or settlement")
    case = await session.scalar(text(_SEAL), params)
    if case is None or not await session.scalar(
        text("""
        SELECT jsonb_array_length(retained_receipt->'calls')=
            (SELECT COUNT(*) FROM workbench_calls WHERE session_id=:sid)
        AND jsonb_array_length(retained_receipt->'decisions')=
            (SELECT COUNT(*) FROM workbench_task_resource_decisions WHERE task_id=tc.task_id)
        FROM workbench_test_cases tc WHERE run_id=:run AND session_id=:sid AND case_id=:case
        """),
        {**params, "case": case},
    ):
        raise TestCleanupPending("The original trial mapping could not be sealed")
    await session.execute(
        text("""DELETE FROM workbench_task_resource_decisions d
        USING workbench_tasks t WHERE t.session_id=:sid AND t.id=d.task_id"""),
        params,
    )
    await session.execute(
        text("""DELETE FROM workbench_external_checks e
        USING workbench_calls c WHERE c.session_id=:sid AND c.id=e.call_id"""),
        params,
    )


async def retire_trial_sessions(session: AsyncSession, run_id: str) -> None:
    """Only a sealed case can release its own session in the caller's transaction."""
    cases = (
        await session.execute(
            text("""
        SELECT session_id,project_id FROM workbench_test_cases
        WHERE run_id=:run AND session_id IS NOT NULL ORDER BY session_id FOR UPDATE
    """),
            {"run": run_id},
        )
    ).all()
    for sid, _ in cases:
        await _seal_trial(session, run_id, str(sid))
        # Keep the entire call tree in one DELETE so its parent references
        # remain valid until the statement boundary. Any failure rolls back all cases.
        for statement in (
            "UPDATE workbench_sessions SET active_task_id=NULL WHERE id=:s",
            "DELETE FROM workbench_method_authorizations WHERE session_id=:s",
            "DELETE FROM workbench_calls WHERE session_id=:s",
            "DELETE FROM workbench_native_grants WHERE session_id=:s",
            "DELETE FROM workbench_approval_log WHERE session_id=:s",
            "DELETE FROM workbench_commands WHERE session_id=:s",
            "DELETE FROM workbench_tasks WHERE session_id=:s",
            "DELETE FROM workbench_sessions WHERE id=:s",
        ):
            await session.execute(text(statement), {"s": sid})

    for project in sorted({pid for _, pid in cases}):
        await session.execute(
            text("""
            UPDATE workbench_projects p SET archived_at=now()
            WHERE p.id=:project AND p.purpose='knowlab-test' AND p.archived_at IS NULL
            AND NOT EXISTS(SELECT FROM workbench_sessions WHERE project_id=p.id)
            AND NOT EXISTS(SELECT FROM workbench_test_cases c WHERE c.project_id=p.id
                AND c.run_id<>:run AND c.session_id IS NOT NULL)
        """),
            {"project": project, "run": run_id},
        )
