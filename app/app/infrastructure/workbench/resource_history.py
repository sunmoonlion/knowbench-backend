"""Owner-scoped execution evidence. Counts, cursors and detail use the same eligible set."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.infrastructure.workbench.owner_visibility import (
    hidden_session,
    hidden_task,
    program_trial_scope,
)

_USAGE = """WITH source_rows AS (
    SELECT c.id AS record_id,c.session_id,c.task_id,c.attempt_id,c.created_at AS at,
           c.updated_at AS receipt_at,c.detail AS d,c.origin,c.source_asset_id::text AS asset_key,
           c.status AS raw_status,c.interaction_id,c.registration_digest,
           c.read_scope_until,c.read_revoked_at,c.parent_call_id,c.digest AS action_digest
    FROM workbench_calls c
    WHERE c.owner_actor_id=:owner AND c.kind='tool' AND c.origin IN ('managed','platform')
    UNION ALL
    SELECT e.id,e.session_id,e.task_id,e.attempt_id,e.created_at,e.created_at,
           e.payload,'skill',e.payload->>'skill_id','read',NULL,NULL,NULL,NULL,NULL,NULL
    FROM workbench_session_events e
    JOIN workbench_sessions s ON s.id=e.session_id AND s.owner_actor_id=:owner
    WHERE e.event_type='capability/skill_read'
    UNION ALL
    SELECT t.id,t.session_id,t.id,NULL,t.created_at,t.updated_at,
           jsonb_build_object('source',t.pack_snapshot->'source',
               'entry_key',t.pack_snapshot#>>'{{trial,entry_key}}'),'registered',NULL,
           t.state,NULL,NULL,NULL,NULL,NULL,NULL
    FROM workbench_tasks t
    WHERE t.pack_source IN ('registry-source','program-trial') AND t.owner_actor_id=:owner
      AND NOT EXISTS(SELECT FROM workbench_calls c WHERE c.task_id=t.id AND c.kind='tool'
                     AND c.owner_actor_id=t.owner_actor_id AND c.detail->>'execution_kind'='registry_script')
), scoped AS (
    SELECT r.*,coalesce(d->'skill_basis',d#>'{{program_turn,skill}}') AS basis,CASE WHEN t.pack_source='program-trial' THEN 'trial' ELSE s.kind END scene,
           CASE WHEN t.pack_source='program-trial' THEN t.idempotency_key END trial_id,
           CASE WHEN t.pack_source='program-trial' THEN t.pack_snapshot#>>'{{trial,platform_basis}}' END platform_basis,
           s.project_id,s.environment_id,t.profile_id,t.state AS task_state,
           t.cancel_requested_at,t.budget->>'currency' AS task_currency,a.step_id,a.role,a.turn_ids,a.thread_id AS attempt_thread,
           CASE WHEN d->>'execution_kind'='formal_instruction'
                THEN NULLIF(a.refs#>>'{{instruction_usage,model}}','') ELSE a.model END AS model,
           -- A formal instruction starts its own Codex turn outside the invoking tool channel.
           CASE WHEN d->>'execution_kind'='formal_instruction' THEN
                 CASE WHEN a.refs->>'capability_call_id'=r.record_id::text
                        AND a.refs->>'runtime_turn_id'=a.refs#>>'{{instruction_request,turn_id}}'
                        AND (a.refs->>'runtime_turn_id'=a.refs#>>'{{instruction_usage,turn_id}}'
                             OR (r.raw_status='dispatching' AND NOT (a.refs ? 'instruction_usage')))
                        AND (a.turn_ids=jsonb_build_array(a.refs->>'runtime_turn_id')
                             OR (r.raw_status='dispatching' AND a.turn_ids='[]'::jsonb))
                      THEN NULLIF(a.refs->>'runtime_turn_id','') END
                ELSE NULLIF(d#>>'{{invocation,turn_id}}','') END AS turn_id,
           i.status AS question,i.expires_at AS question_until,
           COALESCE(d#>'{{formal_method,reference}}',d#>'{{formal_host,reference}}',d#>'{{frozen,reference}}') AS reference,
           COALESCE(d->>'execution_kind','') AS execution,
           COALESCE(d->'source',d->'registered_source',d#>'{{operation,registered_source}}') AS src,
           d#>>'{{authorization,call_id}}' AS authority_key,
           COALESCE(d->>'read_approval_id',CASE WHEN r.read_scope_until IS NOT NULL THEN record_id::text END) AS read_key
    FROM source_rows r
    JOIN workbench_sessions s ON s.id=r.session_id AND s.owner_actor_id=:owner
    LEFT JOIN workbench_tasks t ON t.id=r.task_id AND t.session_id=s.id AND t.owner_actor_id=:owner
    LEFT JOIN workbench_attempts a ON a.id=r.attempt_id AND a.task_id=t.id AND a.session_id=s.id
    LEFT JOIN workbench_interactions i ON i.id=r.interaction_id AND i.session_id=s.id
    WHERE ((NOT {test_session} AND (r.task_id IS NULL OR (t.id IS NOT NULL AND NOT {test_task})
               OR (t.pack_source='turn-program' AND t.idempotency_key=r.record_id::text
                   AND t.pack_digest=r.action_digest AND r.d#>>'{{program_turn,call_id}}'=r.record_id::text
                   AND a.refs->>'conversation_program_id'=r.record_id::text)))
           OR ({program_trial} AND (r.origin='registered' OR r.d->>'execution_kind'='registry_script')))
        AND (r.attempt_id IS NULL OR a.id IS NOT NULL)
        AND (s.project_id IS NULL OR EXISTS(SELECT FROM workbench_projects p
             WHERE p.id=s.project_id AND p.owner_actor_id=:owner AND p.purpose<>'knowlab-test'))
        AND r.at<=:as_of
), applied AS (
    SELECT DISTINCT session_id, basis->>'read_id' AS read_id,
           basis->>'skill_id' AS skill_id, basis->>'digest' AS digest, turn_id
    FROM scoped
    WHERE origin='managed' AND basis IS NOT NULL AND raw_status='succeeded'
      AND receipt_at<=:as_of AND jsonb_typeof(d->'result')='object' AND d#>>'{{result,isError}}' IS DISTINCT FROM 'true'
), identified AS (
    SELECT q.*,basis->>'read_id' AS skill_read_id, x.id AS installed_id,x.status AS asset_state,x.revision AS asset_revision,
           x.detail->>'digest' AS installed_digest,
           reg.source_id, reg.withdrawn_at,reg.disabled_at,reg.control_changed_at,
           COALESCE(x.id,reg.source_id) AS asset_id,
           CASE WHEN origin='skill' OR execution='formal_instruction' OR src->>'kind'='instruction' THEN 'skill'
                WHEN execution IN ('registry_script','skill_script','formal_script') OR src->>'kind' IN ('script','registered_script') THEN 'program'
                ELSE 'mcp' END AS resource,
           CASE WHEN execution='formal_instruction' OR q.turn_id IS NOT NULL OR origin='skill'
                THEN 'codex' ELSE 'direct' END AS mode,
           CASE WHEN used.read_id IS NOT NULL THEN 'used' WHEN raw_status='read' THEN 'read'
                WHEN raw_status='awaiting_approval' AND (question IN ('cancelled','expired') OR question_until<=statement_timestamp()) THEN 'blocked'
                WHEN raw_status IN ('awaiting_approval','pending_dispatch','WAITING','QUEUED','CREATED','READY') THEN 'pending'
                WHEN raw_status IN ('dispatching','RUNNING') THEN 'running'
                WHEN raw_status IN ('succeeded','SUCCEEDED') THEN 'succeeded'
                WHEN raw_status IN ('failed','FAILED') THEN 'failed'
                WHEN raw_status IN ('declined','expired','not_dispatched','REJECTED') THEN 'blocked'
                WHEN raw_status IN ('cancelled','CANCELLED') THEN 'cancelled' ELSE 'unknown' END AS status,
           COALESCE(reference->>'method_id',d#>>'{{formal_host,method_id}}') AS method_id,
           COALESCE(d#>>'{{formal_host,slot}}',step_id) AS step,
           CASE WHEN x.id IS NOT NULL THEN nullif(d->>'account_label','') END AS account,
           -- x is the owner's immutable edition, including after an uninstall. Its revision only tracks authorization.
           CASE WHEN x.kind='skill' THEN coalesce(nullif(x.detail->>'display_name',''),d->>'connection_name')
                WHEN x.kind='connection' THEN d->>'connection_name' WHEN reg.source_id IS NOT NULL THEN reg.name
                WHEN scene='trial' AND src ? 'draft_id' THEN src->>'name' END AS name,
           COALESCE(d->>'version',CASE WHEN reg.source_id IS NOT NULL OR origin='platform' OR execution='formal_function'
             THEN src->>'version' END,CASE WHEN x.kind='skill' THEN x.detail->>'version'
                  WHEN x.kind='connection' THEN d->>'revision' END, reference->>'version') AS version,
           CASE WHEN (reg.source_id IS NOT NULL OR (scene='trial' AND src ? 'draft_id'))
                     AND src->>'kind'='script' AND src->'program_contract' ? 'alternatives'
                     AND d->>'entry_key' IS NOT NULL THEN d->>'entry_key'
                WHEN reg.source_id IS NOT NULL AND reg.program_contract ? 'alternatives'
                     AND src->>'kind'='registered_script' THEN src->>'entry'
                WHEN scene='trial' AND src ? 'draft_id' THEN 'draft_trial'
                WHEN origin='skill' THEN 'skill_read' WHEN reg.source_id IS NOT NULL THEN reg.name
                WHEN (asset_key IS NOT NULL AND x.id IS NULL) OR src->>'kind' IN ('registered_script','registered_instruction')
                 THEN 'method'
                ELSE COALESCE(d#>>'{{operation,operation}}',d#>>'{{tool,name}}',NULLIF(execution,''),'method') END AS action,
           d->>'purpose' AS purpose,
           COALESCE(pref.revision,0) AS revision, COALESCE(pref.hidden,false) AS hidden
    FROM scoped q
    LEFT JOIN applied used ON q.origin='skill' AND used.session_id=q.session_id
          AND used.read_id=q.record_id::text AND used.skill_id=q.asset_key
          AND used.digest=q.d->>'digest' AND used.turn_id=q.turn_id
    LEFT JOIN workbench_capability_assets x ON x.id::text=q.asset_key AND x.owner_actor_id=:owner
    LEFT JOIN workbench_registry_sources reg ON (reg.owner_actor_id=:owner
         OR (reg.owner_actor_id IS NULL AND q.platform_basis IS NOT NULL AND reg.platform_release IS NOT NULL))
         AND reg.source_id::text=coalesce(src->>'source_id',src->>'source') AND reg.version::text=src->>'version'
         AND reg.digest=src->>'digest'
    LEFT JOIN LATERAL (SELECT revision,hidden FROM workbench_usage_preferences h
        WHERE h.actor_id=:owner AND h.record_id=q.record_id ORDER BY revision DESC LIMIT 1) pref ON TRUE
)
"""


def _evidence():

    return _USAGE.format(
        test_task=hidden_task("t"),
        test_session=hidden_session("s"),
        program_trial=program_trial_scope("t", "s"),
    )


def _conditions(filters, args):
    terms = []
    for key in (
        "record_id",
        "task_id",
        "asset_id",
        "version",
        "mode",
        "step",
        "resource",
        "scene",
        "status",
    ):
        value = getattr(filters, key)
        if value is not None:
            terms.append(f"{key}=:{key}")
            args[key] = value
    if filters.skill_read_id:
        terms.append("skill_read_id=:skill_read_id")
        args["skill_read_id"] = str(filters.skill_read_id)
    for key in ("account", "purpose"):
        if value := getattr(filters, key):
            terms.append(f"strpos(lower({key}),lower(:{key}))>0")
            args[key] = value.strip()
    if filters.method_id:
        terms.append(
            "(method_id=:method OR d#>>'{formal_host,parent_method_id}'=:method)"
        )
        args["method"] = str(filters.method_id)
    if filters.decision_id:
        terms.append("d#>>'{method,decision_id}'=:decision")
        args["decision"] = str(filters.decision_id)
    if filters.approval_id:
        terms.append(
            "(read_key=:approval OR authority_key=:approval OR interaction_id::text=:approval)"
        )
        args["approval"] = str(filters.approval_id)
    if filters.since:
        terms.append("at>=:since")
        args["since"] = filters.since
    if filters.until:
        terms.append("at<:until")
        args["until"] = filters.until
    if term := filters.term.strip():
        try:
            identifier = str(UUID(term))
        except ValueError:
            identifier = None
        if identifier and identifier == term.lower():
            # A copied identifier may also occur in another action's free-text description.
            terms.append("""(:term IN (record_id::text, task_id::text, attempt_id::text,
                       asset_id::text, method_id, profile_id))""")
            args["term"] = identifier
        else:
            terms.append(
                """strpos(lower(concat_ws(' ',name,action,purpose,account,step,method_id,profile_id,version)),lower(:term))>0"""
            )
            args["term"] = term
    return " AND ".join(terms) or "TRUE"


_COST = """
LEFT JOIN LATERAL(
    SELECT bool_or(b.script_call_id=z.record_id) AS script_debit,
        array_agg(b.id ORDER BY b.created_at,b.id) AS cost_receipts
    FROM workbench_budget_ledger b
    WHERE b.task_id=z.task_id AND b.entry='consume'
     AND ((b.script_call_id=z.record_id AND b.attempt_id=z.attempt_id)
      OR (b.model_turn_id=z.turn_id AND b.attempt_id=z.attempt_id
          AND z.mode='codex' AND z.turn_ids ? z.turn_id))
) fee ON TRUE"""


class ResourceHistoryRepository:
    session: AsyncSession

    async def history_clock(self):
        return await self.session.scalar(text("SELECT statement_timestamp()"))

    async def usage_rows(self, owner, filters, as_of, after):
        args = {"owner": owner, "as_of": as_of, "take": filters.limit + 1}
        where = _conditions(filters, args)
        show = {"shown": "NOT hidden", "hidden": "hidden", "all": "TRUE"}[
            filters.visibility
        ]
        group = (
            "coalesce(task_id,record_id)" if filters.group == "task" else "record_id"
        )
        seek = ""
        if after:
            seek = "AND (at,group_id)<(:at,:after)"
            args.update(at=after[0], after=after[1])
        sql = (
            _evidence()
            + f""", filtered AS (
            SELECT record_id,at,hidden,{group} AS group_id FROM identified WHERE {where}
        ), ranked AS (
            SELECT *,row_number() OVER (PARTITION BY group_id ORDER BY at DESC,record_id DESC) rn,
                   count(*) OVER (PARTITION BY group_id) AS group_size FROM filtered WHERE {show}
        ), page AS (
            SELECT * FROM ranked WHERE rn=1 {seek} ORDER BY at DESC,group_id DESC LIMIT :take
        ), totals AS (
            SELECT (SELECT count(*) FROM identified) AS total,
                   (SELECT count(*) FROM filtered) AS matched,count(*) AS visible,count(*) FILTER(WHERE rn=1) AS groups
            FROM ranked
        )
        SELECT totals.*,p.group_size,p.group_id,z.record_id,z.at,z.session_id,z.task_id,z.attempt_id,z.scene,z.resource,z.mode,z.name,
               z.action,z.account,z.asset_id,z.version,z.status,z.method_id,z.step,z.hidden,z.revision,
               z.task_currency,fee.script_debit,fee.cost_receipts
        FROM totals LEFT JOIN page p ON TRUE LEFT JOIN identified z ON z.record_id=p.record_id
        {_COST}
        ORDER BY p.at DESC,p.group_id DESC"""
        )
        result = await self.session.execute(text(sql), args)
        return [dict(row) for row in result.mappings()]

    async def usage_evidence(self, owner, record_id):
        sql = (
            _evidence()
            + f"""
            SELECT z.*,fee.script_debit,fee.cost_receipts,auth.call_id AS auth_id,
                   auth.revision AS auth_rev,auth.document AS auth_now,orig.id AS read_id,
                   orig.read_scope_until AS valid_until,orig.read_revoked_at AS revoked,
                   decision.revision AS decision_revision,
                   latest.operation_id AS latest_id, latest.receipt->>'action' AS latest_action,
                   decision.receipt->'deadlines'->>(z.d#>>'{{method,context}}') AS path_expiry,
                   sel.revision AS selection_now,sel.runtime->>'scope_id' AS current_scope,
                   sel.runtime->>'status' AS scope_state,
                   receipt.permission AS native_permission, statement_timestamp() AS checked_at
            FROM identified z
            {_COST}
            LEFT JOIN LATERAL (
                SELECT CASE WHEN count(*)=1 THEN (jsonb_agg(jsonb_build_object(
                    'id',l.interaction_id,'mcp',l.summary->'mcp'
                )))->0 END AS permission
                FROM workbench_approval_log l
                JOIN workbench_interactions i ON i.id=l.interaction_id AND i.session_id=l.session_id
                  AND i.task_id IS NOT DISTINCT FROM l.task_id
                  AND i.attempt_id IS NOT DISTINCT FROM z.attempt_id
                  AND i.kind='tool_approval' AND i.status='consumed' AND i.responded_by=:owner
                  AND i.response->>'decision'='accept'
                  AND i.prompt#>>'{{subject,request_id}}'=l.request_id
                  AND i.prompt#>'{{subject,mcp}}'=l.summary->'mcp'
                  AND i.prompt#>>'{{subject,itemId}}'=l.summary->>'itemId'
                  AND i.prompt#>>'{{subject,threadId}}'=l.summary->>'threadId'
                  AND i.prompt#>>'{{subject,turnId}}'=l.summary->>'turnId'
                WHERE l.session_id=z.session_id AND l.task_id IS NOT DISTINCT FROM z.task_id
                  AND l.method='mcpServer/elicitation/request' AND l.source='user' AND l.decision='accept'
                  AND l.dispatch_at IS NOT NULL AND l.sent_at IS NOT NULL AND l.resolved_at IS NOT NULL
                  AND l.summary->>'registry_action'='mcp_tool_call'
                  AND l.summary->>'threadId'=z.d#>>'{{invocation,thread_id}}'
                  AND l.summary->>'turnId'=z.turn_id
                  AND l.summary->>'itemId'=z.d#>>'{{invocation,call_id}}'
            ) receipt ON z.origin='managed' AND z.resource='mcp' AND z.mode='codex'
            LEFT JOIN workbench_task_resource_decisions decision ON decision.actor_id=:owner
               AND decision.task_id=z.task_id AND decision.operation_id::text=z.d#>>'{{method,decision_id}}'
               AND decision.bindings ? (z.d#>>'{{method,context}}')
            LEFT JOIN LATERAL (
                SELECT recent.operation_id,recent.receipt FROM workbench_task_resource_decisions recent
                WHERE recent.actor_id=:owner AND recent.task_id=decision.task_id
                   AND recent.bindings ? (z.d#>>'{{method,context}}')
                ORDER BY recent.revision DESC LIMIT 1
            ) latest ON TRUE
            LEFT JOIN workbench_method_authorizations auth ON auth.owner_actor_id=:owner
               AND auth.session_id=z.session_id AND auth.call_id::text=z.authority_key
            LEFT JOIN workbench_calls orig ON orig.id::text=z.read_key AND orig.owner_actor_id=:owner AND orig.session_id=z.session_id
                  AND orig.read_scope_until IS NOT NULL
            LEFT JOIN workbench_capability_selections sel ON sel.session_id=z.session_id AND sel.owner_actor_id=:owner
            WHERE z.record_id=:record"""
        )
        row = (
            (
                await self.session.execute(
                    text(sql),
                    {
                        "owner": owner,
                        "record": record_id,
                        "as_of": await self.history_clock(),
                    },
                )
            )
            .mappings()
            .one_or_none()
        )
        if not row:
            raise NotFound("Resource usage record unavailable")
        return dict(row)

    async def set_usage_visibility(self, owner, record_id, body):
        # Serialize both a reused operation number and competing decisions on the same record.
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:owner, 633))"),
            {"owner": str(owner)},
        )
        row = await self.usage_evidence(owner, record_id)
        args = {
            "owner": owner,
            "record": record_id,
            "operation": body.operation_id,
            "revision": body.revision + 1,
            "hidden": body.hidden,
        }
        previous = (
            (
                await self.session.execute(
                    text("""
            SELECT record_id,operation_id,revision,hidden,decided_at FROM workbench_usage_preferences
            WHERE actor_id=:owner AND operation_id=:operation
        """),
                    args,
                )
            )
            .mappings()
            .one_or_none()
        )
        if previous:
            if (
                previous["record_id"] != record_id
                or previous["revision"] != body.revision + 1
                or previous["hidden"] != body.hidden
            ):
                raise IdempotencyConflict("Display choice operation already used")
            return dict(previous)
        if row["revision"] != body.revision or row["hidden"] == body.hidden:
            raise StaleStateVersion("Reload the current display preference")
        saved = (
            (
                await self.session.execute(
                    text("""
            INSERT INTO workbench_usage_preferences(actor_id,record_id,operation_id,revision,hidden)
            VALUES (:owner,:record,:operation,:revision,:hidden)
            RETURNING record_id,operation_id,revision,hidden,decided_at
        """),
                    args,
                )
            )
            .mappings()
            .one()
        )
        return dict(saved)
