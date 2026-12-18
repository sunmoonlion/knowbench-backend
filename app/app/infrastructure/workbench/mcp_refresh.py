"""One durable listing per connection revision, with owner-scoped operation receipts."""

import json
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import IdempotencyConflict, NotFound
from app.domain.workbench.mcp_refresh import RefreshReceipt, fingerprint
from app.infrastructure.workbench.mcp_discovery import stage_page
from app.infrastructure.workbench.mcp_intake import one

FIELDS = """
    d.connection_id,d.id AS discovery_id,d.connection_revision AS revision,
    r.publication_revision,d.finished_at,r.last_checked_at,r.changes,r.held,
    r.notice_at IS NOT NULL AND r.received_at IS NULL AS unread,
    CASE WHEN d.status='fetching' AND d.started_at < statement_timestamp()-interval '2 minutes'
         THEN 'unknown' ELSE d.status END AS status
"""


class RefreshRepository:
    session: AsyncSession

    async def refresh_states(self, owner, assets):
        rows = await self.session.execute(
            text(f"""
            SELECT DISTINCT ON (d.connection_id) {FIELDS},r.continuity,d.config_digest,
            bool_or(r.notice_at IS NOT NULL AND r.received_at IS NULL) OVER (PARTITION BY d.connection_id) AS pending
            FROM workbench_mcp_discoveries d
            JOIN workbench_mcp_refreshes r ON r.discovery_id=d.id
            WHERE d.owner_actor_id=:owner AND d.scope='personal'
              AND d.connection_id=ANY(CAST(:ids AS uuid[]))
            ORDER BY d.connection_id,d.started_at DESC,d.id DESC
            """),
            dict(owner=owner, ids=[a["id"] for a in assets]),
        )
        return {str(row.connection_id): dict(row) for row in rows.mappings()}

    async def refresh_receipt(self, owner, connection, operation, *, claim=None):
        if claim:
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:op,119))"),
                dict(op=f"{owner}/{operation}"),
            )
        row = await one(
            self.session,
            f"""
          SELECT {FIELDS} FROM workbench_mcp_refresh_requests q
          JOIN workbench_mcp_refreshes r USING(discovery_id)
          JOIN workbench_mcp_discoveries d ON d.id=r.discovery_id
          WHERE q.owner_actor_id=:owner AND d.owner_actor_id=:owner AND q.operation_id=:op
          """,
            owner=owner,
            op=operation,
        )
        if claim:
            if not row:
                return None
            if row.revision != claim or str(row.connection_id) != str(connection):
                raise IdempotencyConflict("This refresh request has different content")
        if not row or str(row.connection_id) != str(connection):
            raise NotFound("Refresh receipt not found")
        return RefreshReceipt.model_validate(dict(row))

    async def open_refresh(self, owner, asset, spec, operation):
        sync = asset.get("mcp_sync", {})
        attempt = sync.get("discovery_id")
        if sync.get("status") not in ("fetching", "unknown"):
            if operation is None and not sync:
                prior = (await self.refresh_states(owner, [asset])).get(asset["id"], {})
                sync = {"held": prior.get("held", [])}
            attempt = uuid4()
            await self.session.execute(
                text("""
              INSERT INTO workbench_mcp_discoveries
              (id,service_id,environment,revision,config_digest,scope,status,connection_id,
                connection_revision,owner_actor_id,started_at)
              VALUES(:attempt,:service,:env,:revision,:digest,'personal','fetching',:asset,
                :base,:owner,clock_timestamp())
              """),
                dict(
                    attempt=attempt,
                    service=spec.service_id,
                    env=spec.environment,
                    revision=spec.revision,
                    digest=spec.fingerprint,
                    asset=asset["id"],
                    base=asset["revision"],
                    owner=owner,
                ),
            )
            await self.session.execute(
                text("""
              INSERT INTO workbench_mcp_refreshes
                (discovery_id,previous_digest,last_checked_at,continuity,held)
              VALUES(:id,:digest,cast(cast(:checked as text) as timestamptz),cast(:continuity as jsonb),:held)
              """),
                dict(
                    id=attempt,
                    digest=fingerprint(asset["detail"]["tools"]),
                    checked=asset["detail"].get("checked_at"),
                    continuity=json.dumps(sync.get("continuity", {})),
                    held=sync.get("held", []),
                ),
            )
        if operation is None:
            return attempt
        await self.session.execute(
            text("""
            INSERT INTO workbench_mcp_refresh_requests(owner_actor_id,operation_id,discovery_id)
            VALUES(:owner,:operation,:attempt)
            """),
            dict(owner=owner, operation=operation, attempt=attempt),
        )
        return attempt if attempt != sync.get("discovery_id") else None

    async def record_refresh_page(self, spec, attempt, number, batch, cursor, held):
        await stage_page(self.session, spec, attempt, number, batch, cursor)
        await self.session.execute(
            text("""
            UPDATE workbench_mcp_refreshes SET held=:held WHERE discovery_id=:id
            """),
            dict(held=held, id=attempt),
        )

    async def staged_operations(self, attempt):
        rows = (
            (
                await self.session.execute(
                    text("""
            SELECT page_number,cursor_digest,item_count FROM workbench_mcp_pages
            WHERE discovery_id=:id ORDER BY page_number
            """),
                    dict(id=attempt),
                )
            )
            .mappings()
            .all()
        )
        if not rows or any(
            row.page_number != n or bool(row.cursor_digest) != (n < len(rows))
            for n, row in enumerate(rows, 1)
        ):
            return None
        tools = (
            (
                await self.session.execute(
                    text("""
            SELECT descriptor FROM workbench_mcp_definitions
            WHERE discovery_id=:id ORDER BY page_number,native_name
            """),
                    dict(id=attempt),
                )
            )
            .scalars()
            .all()
        )
        return list(tools) if sum(r.item_count for r in rows) == len(tools) else None

    async def close_refresh(
        self,
        attempt,
        status,
        *,
        publication=None,
        tools=None,
        changes=None,
        held=None,
        continuity=None,
    ):
        saved = await one(
            self.session,
            """
          UPDATE workbench_mcp_discoveries SET status=:status,finished_at=clock_timestamp(),
            count=:count,content_digest=:digest
          WHERE id=:attempt AND status='fetching' RETURNING finished_at
          """,
            status=status,
            attempt=attempt,
            count=len(tools) if tools is not None else None,
            digest=fingerprint(tools) if tools is not None else None,
        )
        if saved:
            await self.session.execute(
                text("""
              UPDATE workbench_mcp_refreshes SET publication_revision=:publication,
                last_checked_at=coalesce(:checked,last_checked_at),
                changes=cast(:changes as jsonb),held=coalesce(:held,held),
                continuity=coalesce(cast(:continuity as jsonb),continuity),notice_at=:notice
              WHERE discovery_id=:id
              """),
                dict(
                    id=attempt,
                    publication=publication,
                    checked=saved.finished_at if publication else None,
                    changes=json.dumps(changes or []),
                    held=held,
                    continuity=json.dumps(continuity)
                    if continuity is not None
                    else None,
                    notice=saved.finished_at
                    if changes or status != "complete"
                    else None,
                ),
            )
        return bool(saved)

    async def refresh_page(self, owner, connection, before):
        from app.domain.workbench.mcp_refresh import RefreshPage

        rows = await self.session.execute(
            text(f"""
          SELECT {FIELDS} FROM workbench_mcp_discoveries d
          JOIN workbench_mcp_refreshes r ON r.discovery_id=d.id
          WHERE d.owner_actor_id=:owner AND d.connection_id=:asset AND d.scope='personal'
          AND (CAST(:before AS uuid) IS NULL OR (d.started_at,d.id)<(
            SELECT started_at,id FROM workbench_mcp_discoveries
            WHERE id=:before AND connection_id=:asset AND owner_actor_id=:owner AND scope='personal'))
          ORDER BY d.started_at DESC,d.id DESC LIMIT 11
        """),
            dict(owner=owner, asset=connection, before=before),
        )
        items = [RefreshReceipt.model_validate(dict(row)) for row in rows.mappings()]
        return RefreshPage(
            items=items[:10], before=items[9].discovery_id if len(items) > 10 else None
        )

    async def receive_refresh(self, owner, connection, discovery):
        row = await one(
            self.session,
            """
            UPDATE workbench_mcp_refreshes r SET received_at=coalesce(r.received_at,clock_timestamp())
            FROM workbench_mcp_discoveries d
            WHERE d.owner_actor_id=:owner AND d.connection_id=:asset AND d.scope='personal'
            AND r.discovery_id=:id AND d.id=r.discovery_id AND r.notice_at IS NOT NULL
            RETURNING r.discovery_id
          """,
            owner=owner,
            asset=connection,
            id=discovery,
        )
        if not row:
            raise NotFound("No such refresh notice")

    async def connected_sessions(self, owner, asset_id, keys):
        from app.domain.workbench.states import TASK_TERMINAL
        from app.infrastructure.workbench.repository import _test_session, _test_task

        if not keys:
            return []
        rows = await self.session.execute(
            text(f"""
            WITH decisions AS (
              SELECT DISTINCT ON (d.task_id,b.key) d.task_id,b.value
              FROM workbench_task_resource_decisions d CROSS JOIN LATERAL jsonb_each(d.bindings) b
              WHERE d.actor_id=:owner ORDER BY d.task_id,b.key,d.revision DESC
            ), choices AS (
              SELECT c.session_id, NULL::uuid AS task_id, c.detail
              FROM workbench_capability_selections c
              WHERE c.owner_actor_id=:owner AND jsonb_exists(c.detail->'bindings',:asset)
              UNION ALL
              SELECT t.session_id,t.id,d.value
              FROM decisions d JOIN workbench_tasks t ON t.id=d.task_id
              WHERE t.owner_actor_id=:owner AND NOT {_test_task("t")}
                AND t.state::text<>ALL(CAST(:terminal AS text[]))
                AND jsonb_exists(d.value->'bindings',:asset)
            )
            SELECT s.id,s.project_id,s.title,s.kind,c.task_id,array_agg(DISTINCT k.name) AS keys_used
            FROM choices c JOIN workbench_sessions s ON s.id=c.session_id
            LEFT JOIN workbench_projects p ON p.id=s.project_id
            CROSS JOIN LATERAL jsonb_array_elements_text(c.detail->'tools') k(name)
            WHERE s.owner_actor_id=:owner AND NOT {_test_session("s")}
              AND s.archived_at IS NULL AND p.archived_at IS NULL
              AND (s.project_id IS NULL OR p.owner_actor_id=:owner)
              AND (c.task_id IS NULL OR c.task_id=s.active_task_id)
              AND k.name=ANY(CAST(:keys AS text[]))
            GROUP BY s.id,c.task_id ORDER BY s.id,c.task_id
            """),
            dict(
                owner=owner,
                asset=asset_id,
                keys=list(keys),
                terminal=list(TASK_TERMINAL),
            ),
        )
        return [
            dict(
                id=s.id,
                project_id=s.project_id,
                title=s.title,
                kind=s.kind,
                task_id=s.task_id,
                operations=sorted(keys[k] for k in s.keys_used),
            )
            for s in rows.mappings()
        ]
