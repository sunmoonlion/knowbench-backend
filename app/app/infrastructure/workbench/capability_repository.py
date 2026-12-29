"""Capability persistence, using the existing application transaction boundary."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.capabilities import DiscoverySettings, default_selection
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.operation_defaults import initial_operations
from app.domain.workbench.tool_operations import OperationCatalog
from app.infrastructure.workbench.connection_changes import ConnectionRepository
from app.infrastructure.workbench.connection_credentials import AccountCredentials
from app.infrastructure.workbench.connection_setup import ConnectionSetups
from app.infrastructure.workbench.conversation_programs import (
    ConversationPrograms,
    initial_programs,
)
from app.infrastructure.workbench.link_actions import LINK_PROGRESS, LinkActions
from app.infrastructure.workbench.mcp_refresh import RefreshRepository
from app.infrastructure.workbench.operation_defaults import DefaultRepository
from app.infrastructure.workbench.operation_labels import OperationLabels
from app.infrastructure.workbench.program_controls import PROGRAM_STATE
from app.infrastructure.workbench.program_recommendations import (
    LATEST_CHOICE,
    RECOMMENDED,
)
from app.infrastructure.workbench.skill_imports import SkillImports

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

# Only a reserve without a final debit, or a settled Job awaiting deletion, is due.
PENDING_SCRIPTS = """
    FROM workbench_calls c
    JOIN workbench_budget_ledger h ON h.script_call_id=c.id AND h.entry='reserve'
    LEFT JOIN workbench_budget_ledger d ON d.script_call_id=c.id AND d.entry='consume'
    WHERE c.detail->>'execution_kind' IN ('formal_script','registry_script')
      AND c.status <> 'pending_dispatch'
      AND (c.detail ? 'script_cleanup_pending' OR d.script_call_id IS NULL)
"""

INSTRUCTION_CLEANUP = """a.ended_at IS NOT NULL
    AND a.refs->'instruction_unit'->>'pending'='true'"""


def row(value):
    result = dict(value)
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


class CapabilityRepositoryMixin(
    ConversationPrograms,
    LinkActions,
    OperationLabels,
    SkillImports,
    DefaultRepository,
    RefreshRepository,
    ConnectionRepository,
    AccountCredentials,
    ConnectionSetups,
):
    default_catalog: OperationCatalog
    session: AsyncSession
    transaction: Callable[[], AbstractAsyncContextManager[Any]]
    get_session: Callable[..., Awaitable[dict[str, Any]]]

    async def capability_context_exists(self, owner, session_id):
        from app.domain.workbench.operation_needs import HELPER

        # Metadata-only fast path. Prior runtime state must still be reconciled,
        # even after all assets have been disabled or removed.
        return bool(
            (
                await self.session.execute(
                    text("""SELECT
            EXISTS (SELECT 1 FROM workbench_capability_assets WHERE owner_actor_id=:o)
            OR EXISTS (SELECT 1 FROM workbench_capability_selections
                WHERE session_id=:s AND (runtime <> '{}'::jsonb OR jsonb_array_length(detail->'programs')>0))
            OR EXISTS(SELECT 1 FROM workbench_registry_service_functions f
                JOIN workbench_sessions s ON s.id=:s AND s.owner_actor_id=:o
                WHERE f.provider='knowbench' AND f.name=:helper AND s.kind IN ('chat','work')
                AND s.wheel='user' AND s.archived_at IS NULL)"""),
                    {"o": owner, "s": session_id, "helper": HELPER},
                )
            ).scalar_one()
        )

    async def personal_resource_rows(self, owner):
        # One statement for the visible installations, their dependencies and the
        # latest registration per source. Exclude credentials, files and method graphs.
        rows = await self.session.execute(
            text(
                """
            SELECT a.id::text AS id, kind, name, a.revision, status, greatest(a.updated_at,i.updated_at) updated_at, detail - 'files' AS detail,
               coalesce(i.tracking AND status='active' AND i.check_issue IS NULL
                        AND i.observed_digest<>detail->>'digest',false) has_update
              FROM workbench_capability_assets a
              LEFT JOIN workbench_skill_installations i ON i.current_id=a.id
             WHERE owner_actor_id=:owner
               AND ((kind='skill' AND i.id IS NOT NULL AND status<>'disconnected') OR (kind='connection' AND
                    COALESCE(detail#>>'{oauth,protocol}','mcp')='mcp'))
            UNION ALL
            (SELECT DISTINCT ON (source_id) source_id::text, 'program', name, version,
                    CASE WHEN program_contract IS NULL AND withdrawn_at IS NULL AND disabled_at IS NULL
                         THEN 'missing_contract' ELSE """
                + PROGRAM_STATE
                + """ END,
                    greatest(registered_at,withdrawn_at,control_changed_at,erased_at,choice.decided_at),
                    jsonb_build_object('purpose', COALESCE(program_contract->>'purpose',''),
                      'version_count', count(*) OVER (PARTITION BY s.source_id),
                      'caller_limits', array_agg(program_contract->>'caller_limit')
                        FILTER (WHERE program_contract IS NOT NULL) OVER (PARTITION BY s.source_id),
                      'recommended_version', max(s.version) FILTER (WHERE """
                + RECOMMENDED
                + """)
                        OVER (PARTITION BY s.source_id),
                      'program_notice', EXISTS (
                        SELECT FROM workbench_program_changes c
                        JOIN workbench_program_notices n USING(owner_actor_id,operation_id)
                        WHERE c.owner_actor_id=s.owner_actor_id AND c.source_id=s.source_id
                          AND n.seen_at IS NULL)),
                    false
               FROM workbench_registry_sources s """
                + LATEST_CHOICE
                + """
              WHERE owner_actor_id=:owner AND kind='script'
              ORDER BY source_id, version DESC)
        """
            ),
            {"owner": owner},
        )
        return await self._visible(
            owner, [dict(r) for r in rows.mappings()], catalog=True
        )

    async def _visible(self, owner, items, *, lock=False, catalog=False):
        from app.domain.workbench.capabilities import external_account
        from app.domain.workbench.mcp_services import current_service

        connections = [
            v
            for v in items
            if v["kind"] == "connection"
            and not external_account(v)
            and (catalog or v["status"] != "disconnected")
        ]
        if connections:
            directory = await self.personal_mcp_services(owner, lock=lock)
            states = await self.refresh_states(owner, connections)
            for v in connections:
                sync = states.get(v["id"])
                if (
                    sync
                    and (sync["publication_revision"] or sync["revision"])
                    == v["revision"]
                ):
                    v["mcp_sync"] = sync
                service = current_service(directory, v["detail"])
                if service and catalog:
                    v.update(service_name=service.name, service_purpose=service.purpose)
                if not service and v["status"] != "disconnected":
                    v["status"] = "disabled"
                    v["detail"] = {**v["detail"], "service_unavailable": True}
        return items

    async def public_mcp_listings(self, specs):
        from app.infrastructure.workbench.mcp_discovery import public_listings

        return await public_listings(self.session, specs)

    async def mcp_account_links(self, owner, services):
        rows = await self.session.execute(
            text("""
          SELECT id::text,name,detail->>'account_label' account_label,
            detail->>'service_id' service_id,detail->'service_revision' service_revision
          FROM workbench_capability_assets
          WHERE owner_actor_id=:owner AND kind='connection' AND status!='disconnected'
            AND detail->>'service_id'=ANY(CAST(:services AS text[]))
            AND COALESCE(detail#>>'{oauth,protocol}','mcp')='mcp'
          ORDER BY updated_at DESC,id"""),
            dict(owner=owner, services=services),
        )
        return [dict(row) for row in rows.mappings()]

    async def personal_mcp_services(self, owner, *, lock=False):
        from app.infrastructure.workbench.mcp_deployments import personal_services
        from app.infrastructure.workbench.mcp_rules import admitted

        directory = await personal_services(self.session, owner, lock=lock)
        self.default_catalog.replace(await admitted(self.session, directory))
        return directory

    async def capability_assets(
        self, owner, *, lock=False, current_only=False, asset_ids=None
    ):
        params = {"o": owner}
        if asset_ids is not None:
            if not asset_ids:
                return []
            params["ids"] = list(asset_ids)
        rows = (
            await self.session.execute(
                text(
                    "SELECT id,owner_actor_id,kind,name,revision,status,"
                    "detail,created_at,updated_at FROM workbench_capability_assets "
                    "WHERE owner_actor_id=:o "
                    + (
                        "AND id=ANY(CAST(:ids AS uuid[])) "
                        if asset_ids is not None
                        else ""
                    )
                    + (
                        "AND (kind<>'skill' OR id IN (SELECT current_id FROM workbench_skill_installations)) "
                        if current_only
                        else ""
                    )
                    + "ORDER BY id"
                    + (" FOR UPDATE" if lock else "")
                ),
                params,
            )
        ).mappings()
        return await self._visible(owner, [row(r) for r in rows], lock=lock)

    async def capability_asset(self, owner, asset_id, *, lock=False):
        q = (
            "SELECT * FROM workbench_capability_assets WHERE owner_actor_id=:o AND id=:id"
            + (" FOR UPDATE" if lock else "")
        )
        r = (
            (await self.session.execute(text(q), {"o": owner, "id": asset_id}))
            .mappings()
            .first()
        )
        if not r:
            raise NotFound("capability not found")
        return (await self._visible(owner, [row(r)], lock=lock))[0]

    async def instruction_read_scope(self, owner, session_id, read_id):
        return await self.session.scalar(
            text("""
                SELECT e.payload->>'scope_id'
                FROM workbench_session_events e
                JOIN workbench_sessions s ON s.id=e.session_id
                WHERE s.owner_actor_id=:owner AND e.session_id=:session_id
                  AND e.id=:read_id AND e.event_type='capability/skill_read'
            """),
            dict(owner=owner, session_id=session_id, read_id=read_id),
        )

    async def instruction_read(
        self, owner, session_id, scope, turn, skill, revision, digest
    ):
        # Only nonempty slices actually returned by the verified reader count.
        # Anchor to the first slice at offset zero, even after a later reread.
        return (
            await self.session.execute(
                text("""
            WITH parts AS (
                SELECT e.id,e.cursor,(payload->>'offset')::int AS start_at,
                       (payload->>'text_end')::int AS end_at,
                       payload->>'eof'='true' AS finished
                FROM workbench_session_events e
                JOIN workbench_sessions s ON s.id=e.session_id
                WHERE s.owner_actor_id=:owner AND e.session_id=:session_id
                  AND e.event_type='capability/skill_read'
                  AND e.payload->>'path'='SKILL.md' AND e.payload ? 'text_end'
                  AND e.payload->>'skill_id'=:skill AND e.payload->>'digest'=:digest
                  AND e.payload->>'revision'=:revision AND e.payload->>'scope_id'=:scope
                  AND e.payload#>>'{invocation,turn_id}'=:turn
            )
            SELECT (array_agg(id ORDER BY cursor) FILTER (WHERE start_at=0))[1]::text
            FROM parts HAVING range_agg(int4range(start_at,end_at)) @>
                int4range(0,max(end_at) FILTER (WHERE finished))
        """),
                dict(
                    owner=owner,
                    session_id=session_id,
                    scope=scope,
                    turn=turn,
                    skill=skill,
                    revision=str(revision),
                    digest=digest,
                ),
            )
        ).scalar_one_or_none()

    async def skill_file(self, owner, asset_id, path):
        data = (
            await self.session.execute(
                text("""
            SELECT f.data FROM workbench_skill_files f
            JOIN workbench_capability_assets a ON a.id=f.asset_id
            WHERE a.owner_actor_id=:owner AND a.kind='skill' AND a.status <> 'disconnected'
              AND f.asset_id=:id AND f.path=:path
        """),
                {"owner": owner, "id": asset_id, "path": path},
            )
        ).scalar_one_or_none()
        if data is None:
            raise NotFound("Skill file not found")
        return bytes(data)

    async def skill_package_files(self, owner, asset_id):
        rows = await self.session.execute(
            text("""
            SELECT f.path,f.data FROM workbench_skill_files f
            JOIN workbench_capability_assets a ON a.id=f.asset_id
            WHERE a.owner_actor_id=:owner AND a.kind='skill' AND f.asset_id=:id
        """),
            {"owner": owner, "id": asset_id},
        )
        return {path: bytes(data) for path, data in rows}

    async def capability_insert(self, asset, *, resources=None, credential=None):
        async with self.transaction():
            result = (
                (
                    await self.session.execute(
                        text("""INSERT INTO workbench_capability_assets
            (id,owner_actor_id,kind,name,status,detail,credential_ref,request_id,request_digest)
            VALUES (:id,:owner_actor_id,:kind,:name,:status,cast(:detail as jsonb),:ref,:request_id,:request_digest)
            ON CONFLICT (owner_actor_id,request_id) DO NOTHING RETURNING *"""),
                        {
                            **asset,
                            "detail": json.dumps(asset["detail"]),
                            "ref": credential.ref if credential else None,
                        },
                    )
                )
                .mappings()
                .first()
            )
            if result:
                if credential:
                    await self.save_account_credential(
                        asset["owner_actor_id"], asset["id"], credential
                    )
                if resources:
                    await self.session.execute(
                        text("""
                        INSERT INTO workbench_skill_files(asset_id,path,data)
                        VALUES (:id,:path,:data)
                    """),
                        [
                            {"id": asset["id"], "path": path, "data": data}
                            for path, data in resources.items()
                        ],
                    )
                return row(result)
            existing = (
                (
                    await self.session.execute(
                        text(
                            "SELECT * FROM workbench_capability_assets WHERE owner_actor_id=:o AND request_id=:r"
                        ),
                        {"o": asset["owner_actor_id"], "r": asset["request_id"]},
                    )
                )
                .mappings()
                .one()
            )
            if existing["request_digest"] != asset["request_digest"]:
                raise IdempotencyConflict("request id was used with other content")
            return row(existing)

    async def capability_update(
        self, owner, asset_id, revision, *, status, detail, credential=None
    ):
        erase = (
            status in ("disconnected", "reauth_required")
            or detail.get("auth") == "none"
        )
        if erase and credential:
            raise ValueError("Cannot keep credentials for an inactive account")
        detail = {k: v for k, v in detail.items() if k != "service_unavailable"}
        result = (
            (
                await self.session.execute(
                    text("""UPDATE workbench_capability_assets
          SET revision=revision+1,status=:status,detail=cast(:detail as jsonb),updated_at=now(),
            credential_ref=CASE WHEN :erase THEN NULL ELSE coalesce(cast(:ref as uuid),credential_ref) END
          WHERE id=:id AND owner_actor_id=:o AND revision=:revision AND kind='connection'
            AND (status!='disconnected' OR :status='disconnected')
          RETURNING *"""),
                    dict(
                        id=asset_id,
                        o=owner,
                        revision=revision,
                        status=status,
                        detail=json.dumps(detail),
                        erase=erase,
                        ref=credential.ref if credential else None,
                    ),
                )
            )
            .mappings()
            .first()
        )
        if not result:
            raise StaleStateVersion("capability changed; reload before saving")
        updated = row(result)
        if updated["kind"] == "connection" and (erase or credential):
            await self.save_account_credential(owner, asset_id, credential)
        if status != "active":
            await self.clear_connection_defaults(owner, updated, "inactive")
        return updated

    async def discovery_settings(self, owner):
        row = (
            (
                await self.session.execute(
                    text("""
            SELECT chat,work,revision FROM workbench_skill_discovery WHERE owner_actor_id=:owner ORDER BY revision DESC LIMIT 1
        """),
                    {"owner": owner},
                )
            )
            .mappings()
            .first()
        )
        return DiscoverySettings.model_validate(
            row or {"chat": True, "work": True, "revision": 0}
        )

    async def update_discovery(self, owner, body):
        async with self.transaction():
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:actor,120))"),
                {"actor": str(owner)},
            )
            prior = (
                (
                    await self.session.execute(
                        text("""
                SELECT chat,work,revision FROM workbench_skill_discovery WHERE owner_actor_id=:owner AND operation_id=:operation_id
            """),
                        {"owner": owner, "operation_id": body.operation_id},
                    )
                )
                .mappings()
                .first()
            )
            updated = DiscoverySettings(
                chat=body.chat, work=body.work, revision=body.revision + 1
            )
            if prior:
                if dict(prior) != updated.model_dump():
                    raise IdempotencyConflict(
                        "Discovery settings differ for this operation"
                    )
                return updated
            if (await self.discovery_settings(owner)).revision != body.revision:
                raise StaleStateVersion(
                    "Check the current discovery settings before saving"
                )
            await self.session.execute(
                text("""
              INSERT INTO workbench_skill_discovery(owner_actor_id,revision,operation_id,chat,work)
              VALUES (:owner,:revision,:operation_id,:chat,:work)
            """),
                {
                    "owner": owner,
                    "operation_id": body.operation_id,
                    **updated.model_dump(),
                },
            )
            return updated

    async def capability_initialize(self, owner, session_id, kind):
        settings = await self.discovery_settings(owner)
        records = (
            await self.connection_defaults(owner) if kind in ("chat", "work") else {}
        )
        assets = (
            await self.capability_assets(owner, current_only=True)
            if kind in ("chat", "work")
            else []
        )
        operations = initial_operations(self.default_catalog, assets, records, kind)
        detail = default_selection(assets, kind, settings, operations)
        if kind in ("chat", "work"):
            detail["programs"], unavailable = await initial_programs(
                self.session, owner, kind
            )
            detail["default_issues"].extend(unavailable)
        await self.session.execute(
            text("""INSERT INTO workbench_capability_selections
            (session_id,owner_actor_id,detail) VALUES (:s,:o,cast(:d as jsonb))"""),
            {"s": session_id, "o": owner, "d": json.dumps(detail)},
        )

    async def capability_selection(self, owner, session_id, *, lock=False):
        await self.get_session(session_id, owner_actor_id=owner)
        await self.session.execute(
            text("""INSERT INTO workbench_capability_selections(session_id,owner_actor_id)
          VALUES (:s,:o) ON CONFLICT DO NOTHING"""),
            {"s": session_id, "o": owner},
        )
        result = (
            (
                await self.session.execute(
                    text(
                        "SELECT * FROM workbench_capability_selections WHERE session_id=:s AND owner_actor_id=:o"
                        + (" FOR UPDATE" if lock else "")
                    ),
                    {"s": session_id, "o": owner},
                )
            )
            .mappings()
            .one()
        )
        return row(result)

    async def capability_save_selection(self, owner, session_id, revision, detail):
        result = (
            (
                await self.session.execute(
                    text("""UPDATE workbench_capability_selections SET revision=revision+1,detail=cast(:d as jsonb),updated_at=now()
          WHERE session_id=:s AND owner_actor_id=:o AND revision=:r RETURNING *"""),
                    {
                        "s": session_id,
                        "o": owner,
                        "r": revision,
                        "d": json.dumps(detail),
                    },
                )
            )
            .mappings()
            .first()
        )
        if not result:
            raise StaleStateVersion("selection changed; reload before saving")
        return row(result)

    async def thread_context_report(self, owner, session_id, thread_id):
        return await self.session.scalar(
            text("""
                SELECT coalesce(e.payload->'tokenUsage',e.payload->'usage')
                  FROM workbench_session_events e
                  JOIN workbench_sessions s ON s.id=e.session_id
                 WHERE s.owner_actor_id=:owner AND s.id=:sid AND s.thread_id=:thread
                   AND e.event_type='thread/tokenUsage/updated'
                   AND e.payload->>'threadId'=:thread
                 ORDER BY e.cursor DESC LIMIT 1
            """),
            {"owner": owner, "sid": session_id, "thread": thread_id},
        )

    async def capability_runtime(self, owner, session_id, runtime):
        await self.session.execute(
            text(
                "UPDATE workbench_capability_selections SET runtime=cast(:r as jsonb) WHERE session_id=:s AND owner_actor_id=:o"
            ),
            {"s": session_id, "o": owner, "r": json.dumps(runtime)},
        )

    async def capability_runtime_by_session(self, session_id):
        r = (
            (
                await self.session.execute(
                    text(
                        "SELECT * FROM workbench_capability_selections WHERE session_id=:s"
                    ),
                    {"s": session_id},
                )
            )
            .mappings()
            .first()
        )
        return row(r) if r else None

    async def capability_runtime_event(
        self, session_id, scope, turn_id, *, started, aborted=False, inventory=None
    ):
        # Late events must never overwrite a newer preparation's token or scope.
        patch = (
            {"status": "applied", "turn_id": turn_id}
            if started
            else {"status": "completed", "aborted": aborted}
        )
        if started and inventory is not None:
            patch["mounted"] = inventory
        if started:
            await self.apply_prepared_selection(session_id, scope, patch)
            return
        await self.session.execute(
            text("""
                UPDATE workbench_capability_selections
                SET runtime=runtime || cast(:patch as jsonb)
                WHERE session_id=:s AND runtime->>'turn_id'=:t
                  AND runtime->>'status'='applied'
            """),
            {"s": session_id, "t": turn_id, "patch": json.dumps(patch)},
        )

    async def lock_capability_sandbox_scope(self, sandbox_id):
        # Match task cancellation and capability actions: Task -> Session ->
        # scope/interaction/call. Stable ordering also serializes bulk recovery.
        await self.session.execute(
            text("""SELECT t.id FROM workbench_tasks t
                JOIN workbench_sessions s ON s.id=t.session_id
                WHERE s.sandbox_id=:sandbox ORDER BY t.id FOR NO KEY UPDATE OF t"""),
            {"sandbox": sandbox_id},
        )
        await self.session.execute(
            text(
                "SELECT id FROM workbench_sessions WHERE sandbox_id=:sandbox ORDER BY id FOR NO KEY UPDATE"
            ),
            {"sandbox": sandbox_id},
        )

    async def capability_revoke_sandbox(self, sandbox_id):
        # A new runner/transport cannot prove continuity of an old turn. Close
        # its authority before accepting more requests, including Skill reads.
        await self.lock_capability_sandbox_scope(sandbox_id)
        await self.session.execute(
            text("""UPDATE workbench_capability_selections c
                SET runtime=(runtime - 'gateway_hash') || cast(:patch as jsonb)
                FROM workbench_sessions s
                WHERE c.session_id=s.id AND s.sandbox_id=:sandbox
                AND c.runtime->>'status' IN ('prepared','applied','completed')"""),
            {
                "sandbox": sandbox_id,
                "patch": json.dumps({"status": "completed", "aborted": True}),
            },
        )

    async def external_accounts(self, owner, status, at, after, limit):
        records = await self.session.execute(
            text("""
            SELECT a.id,a.name,a.status,a.revision,a.detail->>'url' AS service,
              a.detail->>'account_label' AS account,a.detail#>'{oauth,scopes}' AS scopes,
              greatest(a.updated_at,history.activity) AS activity,history.calls,
              (SELECT count(*) FROM workbench_capability_selections b
               WHERE b.owner_actor_id=a.owner_actor_id AND jsonb_exists(b.detail->'bindings',a.id::text)) AS bindings
            FROM workbench_capability_assets a
            CROSS JOIN LATERAL (
              SELECT count(DISTINCT c.id) AS calls, greatest(max(c.updated_at),max(h.created_at)) AS activity
              FROM workbench_calls c
              LEFT JOIN workbench_external_checks h ON h.call_id=c.id
              WHERE c.connection_id=a.id AND c.origin='managed' AND c.owner_actor_id=a.owner_actor_id
                AND c.detail#>>'{tool,name}'='a2a_submit_task'
            ) history
            WHERE a.owner_actor_id=:o AND a.kind='connection' AND a.detail#>>'{oauth,protocol}'='a2a'
              AND (cast(:status AS text) IS NULL OR a.status=:status)
              AND (cast(:at AS timestamptz) IS NULL OR
                  (greatest(a.updated_at,history.activity),a.id)<(:at,cast(:after AS uuid)))
            ORDER BY activity DESC,a.id DESC LIMIT :limit
        """),
            {"o": owner, "status": status, "at": at, "after": after, "limit": limit},
        )
        return [dict(r) for r in records.mappings()]

    async def external_submissions(self, owner, connection, at, after, limit):
        records = await self.session.execute(
            text("""
           SELECT c.* FROM workbench_calls c
           JOIN workbench_sessions s ON s.id=c.session_id AND s.owner_actor_id=c.owner_actor_id
           WHERE c.owner_actor_id=:o AND c.connection_id=:a AND c.origin='managed'
             AND c.detail#>>'{tool,name}'='a2a_submit_task'
             AND (cast(:at AS timestamptz) IS NULL OR (c.created_at,c.id)<(:at,cast(:after AS uuid)))
           ORDER BY c.created_at DESC,c.id DESC LIMIT :limit
        """),
            {"o": owner, "a": connection, "at": at, "after": after, "limit": limit},
        )
        return [row(r) for r in records.mappings()]

    async def external_evidence(self, call):
        # A pre-upgrade reconciliation counts only on the original account and work.
        result = await self.session.execute(
            text("""
          SELECT recent.id,recent.status,recent.action,recent.created_at,known.remote_id,known.remote_state,
              EXISTS(SELECT 1 FROM workbench_external_checks h WHERE h.call_id=c.id AND h.action='cancel') AS canceled,
              ARRAY(SELECT DISTINCT r.detail#>>'{result,structuredContent,id}'
                FROM workbench_calls r
                WHERE r.owner_actor_id=c.owner_actor_id AND r.connection_id=c.connection_id AND r.session_id=c.session_id
                  AND r.origin='managed' AND r.status='succeeded'
                  AND r.detail->>'revision'=c.detail->>'revision'
                  AND r.detail#>>'{tool,name}'='a2a_reconcile_task'
                  AND r.detail#>>'{arguments,call_id}'=c.id::text
                  AND r.detail#>>'{result,structuredContent,submission_call_id}'=c.id::text LIMIT 2) AS reconciled
          FROM workbench_calls c
          LEFT JOIN LATERAL (SELECT * FROM workbench_external_checks h WHERE h.call_id=c.id
               ORDER BY created_at DESC,id DESC LIMIT 1) recent ON TRUE
          LEFT JOIN LATERAL (SELECT * FROM workbench_external_checks h WHERE h.call_id=c.id
               AND status='confirmed' ORDER BY created_at DESC,id DESC LIMIT 1) known ON TRUE
          WHERE c.id=:id AND c.owner_actor_id=:o
        """),
            {"id": call["id"], "o": call["owner_actor_id"]},
        )
        return dict(result.mappings().one())

    async def legacy_cancellation(self, call, remote_id):
        return await self.session.scalar(
            text("""
            SELECT EXISTS(SELECT 1 FROM workbench_calls r WHERE r.owner_actor_id=:owner
              AND r.connection_id=:connection AND r.origin='managed'
              AND r.detail#>>'{tool,name}'='a2a_cancel_task' AND r.detail#>>'{arguments,id}'=:remote
              AND r.status IN ('dispatching','unknown','succeeded'))
        """),
            {
                "owner": call["owner_actor_id"],
                "connection": call["connection_id"],
                "remote": remote_id,
            },
        )

    async def claim_external_check(self, check_id, call_id, body):
        result = await self.session.scalar(
            text("""
          INSERT INTO workbench_external_checks (id,call_id,action,snapshot,status)
          VALUES (:id,:call,:action,:snapshot,'checking') ON CONFLICT DO NOTHING RETURNING id
        """),
            {
                "id": check_id,
                "call": call_id,
                "action": body.action,
                "snapshot": body.snapshot,
            },
        )
        return bool(result)

    async def finish_external_check(self, check_id, receipt):
        await self.session.execute(
            text("""
            UPDATE workbench_external_checks SET status=:status,remote_id=:remote,remote_state=:state
            WHERE id=:id AND status='checking'
        """),
            {
                "id": check_id,
                "remote": receipt[0] if receipt else None,
                "state": receipt[1] if receipt else None,
                "status": "confirmed" if receipt else "unknown",
            },
        )

    async def record_browser_step(self, owner, call_id, generation, step, event, proof):
        saved = await self.session.scalar(
            text("""
            INSERT INTO workbench_browser_steps(call_id,generation,step,event,proof)
            SELECT c.id,:generation,:step,:event,:proof FROM workbench_calls c
            WHERE c.id=:id AND c.owner_actor_id=:owner AND c.status='dispatching'
                AND c.detail#>>'{operation,browser,location}'='cloud_browser'
            ON CONFLICT DO NOTHING RETURNING ordinal
        """),
            dict(
                owner=owner,
                id=call_id,
                generation=generation,
                step=step,
                event=event,
                proof=proof,
            ),
        )
        return saved is not None

    async def turn_operation_records(self, owner, session_id, thread, turn, generation):
        """Counts include pending decisions. Only the actual receipt proves the result."""
        rows = await self.session.execute(
            text("""SELECT c.connection_id, c.detail#>>'{tool,name}' AS name,
                    c.detail->>'revision' AS revision, count(*) AS records,
                    (array_agg(c.id ORDER BY c.created_at DESC,c.id DESC))[1] AS latest
                FROM workbench_calls c
                WHERE c.origin='managed' AND c.kind='tool' AND c.owner_actor_id=:owner
                  AND c.session_id=:sid AND c.connection_id IS NOT NULL
                  AND c.detail->>'runtime'=:generation
                  AND c.detail#>>'{invocation,thread_id}'=:thread
                  AND c.detail#>>'{invocation,turn_id}'=:turn
                  AND c.detail#>>'{invocation,server}'='sunmoon_capabilities'
                GROUP BY 1,2,3"""),
            {
                "owner": owner,
                "sid": session_id,
                "thread": thread,
                "turn": turn,
                "generation": generation,
            },
        )
        return [dict(r) for r in rows.mappings()]

    async def capability_calls(self, owner, session_id, call_id=None):
        await self.get_session(session_id, owner_actor_id=owner)
        return [
            row(r)
            for r in (
                await self.session.execute(
                    text(
                        f"""SELECT c.*, {DECISION_VIEW}, grant_call.read_revoked_at AS origin_read_revoked_at,
                        {ACTION_EVIDENCE}
                        FROM workbench_calls c LEFT JOIN workbench_calls grant_call
                        ON grant_call.id=cast(c.detail->>'read_approval_id' AS uuid)
                        AND grant_call.owner_actor_id=c.owner_actor_id AND grant_call.session_id=c.session_id
                        WHERE c.origin='managed' AND c.owner_actor_id=:o AND c.session_id=:s
                        AND (cast(:call_id AS uuid) IS NULL OR c.id=cast(:call_id AS uuid))
                        ORDER BY c.created_at DESC LIMIT 100"""
                    ),
                    {"o": owner, "s": session_id, "call_id": call_id},
                )
            ).mappings()
        ]

    async def capability_call_by_invocation(self, owner, session_id, invocation_key):
        result = (
            (
                await self.session.execute(
                    text("""SELECT * FROM workbench_calls
            WHERE owner_actor_id=:o AND session_id=:s AND call_key=:k AND origin='managed'"""),
                    {"o": owner, "s": session_id, "k": invocation_key},
                )
            )
            .mappings()
            .first()
        )
        return row(result) if result else None

    async def cleanup_backlog(self):
        # Retries update call/Attempt metadata. Only immutable lifecycle times
        # measure how long a reservation or a retired unit has actually waited.
        counts = await self.session.execute(
            text(f"""
            SELECT 'metered_scripts' AS queue, count(*) AS pending,
                floor(greatest(0, extract(epoch FROM statement_timestamp()
                    - min(h.created_at))))::bigint AS oldest_seconds
                {PENDING_SCRIPTS}
            UNION ALL
            SELECT 'instruction_units', count(*),
                floor(greatest(0, extract(epoch FROM statement_timestamp()
                    - min(a.ended_at))))::bigint
            FROM workbench_attempts a WHERE {INSTRUCTION_CLEANUP}
        """)
        )
        return {
            queue: {"pending": pending, "oldest_seconds": age}
            for queue, pending, age in counts
        }

    async def pending_metered_scripts(self):
        result = await self.session.execute(
            text(
                "SELECT c.* "
                + PENDING_SCRIPTS
                + """
                AND (c.receipt_retry_at IS NULL OR c.receipt_retry_at <= now())
                ORDER BY c.receipt_retry_at NULLS FIRST, c.updated_at,c.id LIMIT 100"""
            )
        )
        return [row(r) for r in result.mappings()]

    async def capability_pending_scripts(self):
        result = await self.session.execute(
            text("""SELECT * FROM workbench_calls
            WHERE status='dispatching' AND detail->>'execution_kind'='skill_script'
            AND (receipt_retry_at IS NULL OR receipt_retry_at <= now())
            ORDER BY receipt_retry_at NULLS FIRST,updated_at,id LIMIT 20""")
        )
        return [row(r) for r in result.mappings()]

    async def record_call_poll(self, call, problem=None, delay=0):
        # A concurrent settlement wins. Polling must never move the dispatch deadline.
        async with self.transaction():
            await self.session.execute(
                text("""
                UPDATE workbench_calls SET receipt_problem=:problem,
                    receipt_retry_at=clock_timestamp() + make_interval(secs => :delay)
                WHERE id=:id AND status=:state AND updated_at=:observed
                AND receipt_retry_at IS NOT DISTINCT FROM CAST(:prior AS timestamptz)
            """),
                {
                    "id": call["id"],
                    "state": call["status"],
                    "observed": call["updated_at"],
                    "prior": call.get("receipt_retry_at"),
                    "problem": problem,
                    "delay": delay,
                },
            )

    async def capability_call(self, owner, call_id, *, lock=False):
        r = (
            (
                await self.session.execute(
                    text(
                        f"SELECT c.*, {DECISION_VIEW}, {ACTION_EVIDENCE} FROM workbench_calls c WHERE c.origin='managed' AND c.owner_actor_id=:o AND c.id=:id"
                        + (" FOR UPDATE OF c" if lock else "")
                    ),
                    {"o": owner, "id": call_id},
                )
            )
            .mappings()
            .first()
        )
        if not r:
            raise NotFound("call not found")
        return row(r)
