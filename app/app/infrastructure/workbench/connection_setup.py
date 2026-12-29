"""The operation number, not the asset name or a token, identifies one result."""

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.connection_setup import ConnectionResult, ConnectionResults
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.infrastructure.workbench.catalog_entries import entry
from app.infrastructure.workbench.mcp_intake import one
from app.infrastructure.workbench.oauth_operations import Authorizations

_FIELDS = """
    operation_id,service_id,service_revision,service_name,connection_name,auth,target_id,target_revision,handoff_id,
    connection_id,revision,discovery_id,started_at,finished_at,
    provider_id,expires_at,requested,granted,coalesce(revocation,'none') AS revocation,
    CASE WHEN status='authorizing' THEN CASE WHEN expires_at<=statement_timestamp() THEN 'expired' ELSE status END
        WHEN finished_at IS NULL AND coalesce(claimed_at,started_at)<statement_timestamp()-interval '2 minutes'
        THEN 'unknown' ELSE status END AS status
"""


_RESULTS = "workbench_mcp_setups LEFT JOIN workbench_mcp_oauth USING(owner_actor_id,operation_id)"


class ConnectionSetups(Authorizations):
    session: AsyncSession

    async def setup_result(self, owner, operation):
        item = await self.prior_setup(owner, operation, claim=None)
        if item is None:
            raise NotFound("Connection result not found")
        return item

    async def prior_setup(self, owner, operation, *, claim):
        if claim:
            # Keep the lock local to the claim transaction, never across discovery.
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:actor,122))"),
                dict(actor=str(owner)),
            )
        row = await one(
            self.session,
            f"""SELECT {_FIELDS}, request_digest FROM {_RESULTS}
            WHERE owner_actor_id=:owner AND operation_id=:op""",
            owner=owner,
            op=operation,
        )
        if not row:
            return None
        if claim and claim != row.request_digest:
            raise IdempotencyConflict("The operation has different content")
        data = dict(row)
        data.pop("request_digest")
        return ConnectionResult.model_validate(data)

    async def setup_results(self, owner, before):
        args = dict(owner=owner)
        cursor = ""
        if before:
            prior = await self.setup_result(owner, before)
            args.update(before=before, started=prior.started_at)
            cursor = "AND (started_at,operation_id)<(:started,:before)"
        rows = (
            (
                await self.session.execute(
                    text(f"""
            SELECT {_FIELDS} FROM {_RESULTS} WHERE owner_actor_id=:owner {cursor}
            ORDER BY started_at DESC,operation_id DESC LIMIT 13
        """),
                    args,
                )
            )
            .mappings()
            .all()
        )
        return ConnectionResults(
            items=[ConnectionResult.model_validate(dict(item)) for item in rows[:12]],
            before=rows[11].operation_id if len(rows) > 12 else None,
        )

    async def begin_setup(self, owner, op, request, spec, auth, handoff, asset, name):
        claimed = await one(
            self.session,
            """
            INSERT INTO workbench_mcp_setups(owner_actor_id,operation_id,request_digest,service_id,
                service_revision,auth,handoff_id,target_id,target_revision,expected_subject,service_name,connection_name,status)
            VALUES(:owner,:op,:request,:service,:version,:auth,:handoff,:target,:revision,:subject,:service_name,:connection_name,:phase)
            ON CONFLICT DO NOTHING RETURNING operation_id""",
            owner=owner,
            op=op,
            request=request,
            service=spec.service_id,
            version=spec.revision,
            service_name=spec.name,
            connection_name=name,
            auth=auth,
            handoff=handoff,
            target=asset["id"] if asset else None,
            revision=asset["revision"] if asset else None,
            phase="authorizing" if auth == "oauth" else "checking",
            subject=(
                asset["detail"]["oauth"]["account_id"]
                if auth == "oauth"
                else asset["detail"]["bearer_subject"]
            )
            if asset
            else None,
        )
        if not claimed:
            raise StaleStateVersion("Check the original connection result")

    async def move_setup(
        self, owner, operation, status, *, saved=None, discovery=None, previous=None
    ):
        changed = await one(
            self.session,
            """
            UPDATE workbench_mcp_setups SET status=:status,
              finished_at=CASE WHEN :status IN ('discovering','exchanging','granted','unknown') THEN NULL ELSE clock_timestamp() END,
              connection_id=coalesce(connection_id,:asset),revision=coalesce(revision,:revision),
              discovery_id=coalesce(discovery_id,:discovery)
            WHERE owner_actor_id=:owner AND operation_id=:op AND status=:previous
            RETURNING operation_id""",
            owner=owner,
            op=operation,
            status=status,
            asset=saved["id"] if saved else None,
            revision=saved["revision"] if saved else None,
            discovery=discovery,
            previous=previous
            or ("discovering" if discovery and not saved else "checking"),
        )
        if not changed:
            raise StaleStateVersion("Check the original connection result")

    async def publish_setup_tools(self, owner, asset, detail):
        # No tool was available at this revision until its first complete listing.
        updated = await one(
            self.session,
            """
            UPDATE workbench_capability_assets SET detail=CAST(:detail AS jsonb),catalog_entry=CAST(:entry AS jsonb),updated_at=clock_timestamp()
            WHERE id=:id AND owner_actor_id=:owner AND kind='connection' AND status='active'
              AND revision=:rev AND credential_ref=:ref AND detail->'tools'='[]'::jsonb
            RETURNING id""",
            owner=owner,
            id=asset["id"],
            rev=asset["revision"],
            ref=asset["credential_ref"],
            entry=entry("connection", asset["name"], detail),
            detail=json.dumps(detail),
        )
        if not updated:
            raise StaleStateVersion("The connection changed during discovery")
