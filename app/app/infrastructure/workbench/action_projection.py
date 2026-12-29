"""Read-only proof projections shared by actions and their original receipts."""

from app.infrastructure.workbench.link_actions import LINK_PROGRESS

ACTION_EVIDENCE = (
    LINK_PROGRESS
    + """,
    (SELECT jsonb_agg(jsonb_build_object(
        'generation', e.generation, 'step', e.step, 'event', e.event,
        'proof', e.proof, 'recorded_at', e.recorded_at
    ) ORDER BY e.ordinal) FROM workbench_browser_steps e WHERE e.call_id=c.id) AS browser_steps
"""
)

# Both approval routes read the same original decision. Expose no answer token,
# free text, native binding or vendor result through this projection.
DECISION_VIEW = """
 (select jsonb_build_object(
     'status',case when i.status='pending' and i.expires_at<=statement_timestamp() then 'expired' else i.status end,
     'method_basis',case when c.detail->'formal_host'->>'task_id'=i.task_id::text and
         i.prompt->'subject'->'method_basis'->>'decline_impact'='end_execution'
         then i.prompt->'subject'->'method_basis' end,
     'reason',case when i.prompt->'subject'->>'approval_reason' in
         ('per_action','deferred','platform','unresolved','out_of_scope','revoked','unverified')
         then i.prompt->'subject'->>'approval_reason' end,
     'target_state_version',i.target_state_version,
     'expires_at',i.expires_at,
     'options',case when i.status='pending' and (i.expires_at is null or i.expires_at>statement_timestamp())
         and c.status='awaiting_approval'
         then (select coalesce(jsonb_agg(opt->>'value'),'[]'::jsonb)
            from jsonb_array_elements(i.prompt->'options') opt
            where not jsonb_exists(opt,'id') and opt->>'value' in ('accept','accept_read_scope','decline'))
         else '[]'::jsonb end,
     'choice',case when i.status='consumed' and i.responded_by=c.owner_actor_id
            then case when i.response->>'decision'='accept' and i.response->>'remember_read'='true'
                 then 'accept_read_scope' else i.response->>'decision' end end,
     'answer_id',case when i.status='consumed' and i.responded_by=c.owner_actor_id then i.response->>'answer_id' end,
     'decided_at',case when i.status='consumed' and i.responded_by=c.owner_actor_id then i.consumed_at end)
   from workbench_interactions i
   where i.id=c.interaction_id and i.kind='tool_approval' and i.audience='owner'
     and i.session_id=c.session_id and i.subject_digest=c.digest
     and ((i.task_id is not distinct from c.task_id and i.attempt_id is not distinct from c.attempt_id)
        or (c.detail#>>'{program_turn,call_id}'=c.id::text and i.task_id is null and i.attempt_id is null))
     and i.prompt->'subject'->>'capability_call_id'=c.id::text
     and i.prompt->'subject'->>'approval_kind'='business'
     and i.prompt->'subject'->>'native_binding' is null and i.prompt->'subject'->>'request_id' is null
 ) AS business_decision,
 (SELECT coalesce(f.issue,f.state) FROM workbench_script_funding f
         WHERE f.reference=c.id) AS script_funding
"""
INSTRUCTION_CLEANUP = """a.ended_at IS NOT NULL
    AND a.refs->'instruction_unit'->>'pending'='true'"""


def row(value):
    result = dict(value)
    result.pop("catalog_entry", None)
    # Calls without a matching interaction keep their original ledger shape.
    if result.get("local_progress") is None:
        result.pop("local_progress", None)
    if result.get("browser_steps") is None:
        result.pop("browser_steps", None)
    if result.get("script_funding") is None:
        result.pop("script_funding", None)
    if result.get("business_decision") is None:
        result.pop("business_decision", None)
    for key in (
        "id",
        "owner_actor_id",
        "session_id",
        "connection_id",
        "interaction_id",
        "source_asset_id",
        "parent_call_id",
        "task_id",
        "attempt_id",
    ):
        if result.get(key) is not None:
            result[key] = str(result[key])
    return result
