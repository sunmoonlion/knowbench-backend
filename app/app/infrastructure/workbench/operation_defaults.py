"""Append-only preference revisions. A saved receipt never rewrites a later choice."""

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import IdempotencyConflict


class DefaultRepository:
    session: AsyncSession

    async def connection_defaults(self, owner):
        rows = (
            await self.session.execute(
                text("""
          SELECT DISTINCT ON (connection_id) connection_id,revision,reason,choices
          FROM workbench_operation_defaults WHERE owner_actor_id=:owner
          ORDER BY connection_id,revision DESC
        """),
                {"owner": owner},
            )
        ).mappings()
        return {str(r["connection_id"]): dict(r) for r in rows}

    async def lock_default_request(self, owner, operation, fingerprint):
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,121))"),
            {"key": str(owner)},
        )
        row = (
            (
                await self.session.execute(
                    text("""
            SELECT connection_id,revision,operation_id,request_digest
            FROM workbench_operation_defaults WHERE owner_actor_id=:owner AND operation_id=:op
        """),
                    {"owner": owner, "op": operation},
                )
            )
            .mappings()
            .first()
        )
        if row and row["request_digest"] != fingerprint:
            raise IdempotencyConflict("This operation already saved different defaults")
        return dict(row) if row else None

    async def save_connection_defaults(
        self, owner, asset, revision, reason, choices, *, request=None, fingerprint=None
    ):
        result = (
            (
                await self.session.execute(
                    text("""
            INSERT INTO workbench_operation_defaults(owner_actor_id,connection_id,revision,asset_revision,
                reason,choices,operation_id,request_digest,basis)
            VALUES(:owner,:id,:revision,:asset_revision,:reason,CAST(:choices AS jsonb),:op,:digest,:basis)
            RETURNING connection_id,revision,operation_id
        """),
                    {
                        "owner": owner,
                        "id": asset["id"],
                        "revision": revision,
                        "asset_revision": asset["revision"],
                        "reason": reason,
                        "choices": json.dumps(choices),
                        "op": request.operation_id if request else None,
                        "digest": fingerprint,
                        "basis": request.basis if request else None,
                    },
                )
            )
            .mappings()
            .one()
        )
        return dict(result)

    async def clear_connection_defaults(self, owner, asset, reason):
        if asset["kind"] != "connection":
            return
        prior = (
            (
                await self.session.execute(
                    text("""
            SELECT revision,choices FROM workbench_operation_defaults
            WHERE owner_actor_id=:owner AND connection_id=:id ORDER BY revision DESC LIMIT 1
        """),
                    {"owner": owner, "id": asset["id"]},
                )
            )
            .mappings()
            .first()
        )
        if prior and any(prior["choices"].values()):
            await self.save_connection_defaults(
                owner, asset, prior["revision"] + 1, reason, {}
            )
