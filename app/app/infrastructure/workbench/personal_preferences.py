from __future__ import annotations

import uuid
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy import text as sa_text
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.collaboration_rules import CollaborationRules
from app.domain.workbench.errors import (
    NotFound,
    StaleStateVersion,
)
from app.infrastructure.workbench.collaboration_rules import active_rules
from app.infrastructure.workbench.model_connections import (
    lock_model_identity,
)
from app.infrastructure.workbench.transaction_support import _j


class PersonalPreferences:
    session: AsyncSession

    async def collaboration_rules(self, owner_actor_id: str) -> CollaborationRules:
        return await active_rules(self.session, owner_actor_id)

    async def get_prefs(self, owner_actor_id: str) -> dict[str, Any]:
        r = await self.session.execute(
            text(
                "select revision, approval_policy, role_bindings, reviewer, updated_at from workbench_user_prefs where owner_actor_id = :o"
            ),
            {"o": owner_actor_id},
        )
        row = r.mappings().first()
        if row is None:
            return {
                "revision": 0,
                "approval_policy": "on-request",
                "role_bindings": {},
                "reviewer": None,
                "updated_at": None,
            }
        return dict(row)

    # ---- 长期记忆（0019 §四）----
    async def list_memories(
        self, owner_actor_id: str, *, enabled_only: bool = False
    ) -> list[dict[str, Any]]:
        sql = (
            "select id, kind, text, source, enabled, created_at, updated_at from workbench_memories "
            "where owner_actor_id = :o"
            + (" and enabled" if enabled_only else "")
            + " order by created_at, id"
        )
        r = await self.session.execute(text(sql), {"o": owner_actor_id})
        return [{**dict(m), "id": str(m["id"])} for m in r.mappings().all()]

    async def insert_memory(
        self, *, owner_actor_id: str, kind: str, text: str, source: dict | None
    ) -> dict[str, Any]:
        r = await self.session.execute(
            sa_text(
                """insert into workbench_memories (owner_actor_id, kind, text, source)
                   values (:o, :k, :t, cast(:s as jsonb))
                   returning id, kind, text, source, enabled, created_at, updated_at"""
            ),
            {
                "o": owner_actor_id,
                "k": kind,
                "t": text,
                "s": _j(source) if source is not None else None,
            },
        )
        m = r.mappings().one()
        return {**dict(m), "id": str(m["id"])}

    async def update_memory(
        self,
        memory_id: str,
        *,
        owner_actor_id: str,
        text: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        sets = ["updated_at = now()"]
        params: dict[str, Any] = {"i": memory_id, "o": owner_actor_id}
        if text is not None:
            sets.append("text = :t")
            params["t"] = text
        if enabled is not None:
            sets.append("enabled = :e")
            params["e"] = enabled
        r = await self.session.execute(
            sa_text(
                f"update workbench_memories set {', '.join(sets)} where id = :i and owner_actor_id = :o "
                "returning id, kind, text, source, enabled, created_at, updated_at"
            ),
            params,
        )
        m = r.mappings().first()
        return {**dict(m), "id": str(m["id"])} if m else None

    async def delete_memory(self, memory_id: str, *, owner_actor_id: str) -> bool:
        r = await self.session.execute(
            sa_text(
                "delete from workbench_memories where id = :i and owner_actor_id = :o"
            ),
            {"i": memory_id, "o": owner_actor_id},
        )
        return (cast(CursorResult[Any], r).rowcount or 0) > 0

    async def clear_memories(self, owner_actor_id: str) -> int:
        r = await self.session.execute(
            sa_text("delete from workbench_memories where owner_actor_id = :o"),
            {"o": owner_actor_id},
        )
        return int(cast(CursorResult[Any], r).rowcount or 0)

    async def lock_preferences(self, owner: str) -> None:
        await lock_model_identity(self.session, owner)

    async def preference_receipt(
        self, owner: str, operation: uuid.UUID
    ) -> dict[str, Any]:
        result = (
            (
                await self.session.execute(
                    text("""
            SELECT operation,revision,at,role_bindings,approval_policy,reviewer
            FROM workbench_preference_receipts WHERE owner_actor_id=:o AND operation=:op
        """),
                    dict(o=owner, op=operation),
                )
            )
            .mappings()
            .one_or_none()
        )
        if not result:
            raise NotFound("Preference receipt unavailable")
        return dict(result)

    async def record_preferences(
        self,
        owner: str,
        *,
        operation: uuid.UUID,
        expected_revision: int,
        policy: str,
        bindings: dict[str, Any],
        reviewer: dict | None,
    ) -> dict[str, Any]:
        await self.lock_preferences(owner)
        args = dict(
            o=owner,
            op=operation,
            rev=expected_revision,
            policy=policy,
            roles=_j(bindings),
            reviewer=_j(reviewer) if reviewer else None,
        )
        if await self.session.scalar(
            text(
                "SELECT 1 FROM workbench_preference_receipts WHERE owner_actor_id=:o AND operation=:op"
            ),
            args,
        ):
            raise StaleStateVersion("Check the original preference receipt")
        # Save the complete, validated set. A cleared role must not reappear from an earlier patch.
        await self.session.execute(
            text("""
            INSERT INTO workbench_user_prefs(owner_actor_id) VALUES(:o)
            ON CONFLICT(owner_actor_id) DO NOTHING
        """),
            args,
        )
        result = await self.session.scalar(
            text("""
          WITH saved AS (
            UPDATE workbench_user_prefs SET approval_policy=:policy,
                role_bindings=CAST(:roles AS jsonb), reviewer=CAST(:reviewer AS jsonb),
                revision=revision+1,updated_at=clock_timestamp()
            WHERE owner_actor_id=:o AND revision=:rev
            RETURNING owner_actor_id,approval_policy,role_bindings,reviewer,revision,updated_at
          )
          INSERT INTO workbench_preference_receipts
            (owner_actor_id,approval_policy,role_bindings,reviewer,revision,at,operation)
          SELECT saved.*,:op FROM saved RETURNING revision
        """),
            args,
        )
        if result is None:
            raise StaleStateVersion("Preferences changed")
        return await self.preference_receipt(owner, operation)
