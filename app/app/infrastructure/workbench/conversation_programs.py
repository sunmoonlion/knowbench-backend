"""Default receipts are append-only. Program visibility stays scoped to the owner."""

import json
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.conversation_programs import (
    ConversationVersion,
    ProgramDefaultReceipt,
    ProgramDefaults,
    SaveProgramDefaults,
)
from app.domain.workbench.program_catalog import CatalogEntry, index, summary
from app.infrastructure.workbench.program_controls import PROGRAM_STATE
from app.infrastructure.workbench.program_recommendations import VALID_CONTENT

_SUMMARY = f"""
    s.source_id,s.version,s.kind,s.digest,s.name,s.control_revision,s.program_contract,
    {PROGRAM_STATE} AS state, {VALID_CONTENT} AS verified
"""


async def latest_defaults(
    session: AsyncSession, owner: str
) -> ProgramDefaultReceipt | None:
    result = await session.execute(
        text("""
            SELECT operation_id, revision, choices, saved_at FROM workbench_program_defaults
            WHERE owner_actor_id=:owner ORDER BY revision DESC LIMIT 1
        """),
        {"owner": owner},
    )
    row = result.mappings().first()
    return ProgramDefaultReceipt.model_validate(row) if row is not None else None


async def program_rows(
    session: AsyncSession,
    owner: str,
    pins: Sequence[ConversationVersion],
    *,
    lock: bool = False,
) -> list[CatalogEntry]:
    if not pins:
        return []
    # Do not replace a retired selection with a newer revision, even for display.
    result = await session.execute(
        text(
            f"""
            SELECT {_SUMMARY} FROM workbench_registry_sources s
            JOIN (SELECT DISTINCT source_id,version FROM
                jsonb_to_recordset(CAST(:lookup AS jsonb)) AS item(source_id uuid,version int)
            ) p USING(source_id,version)
            WHERE s.owner_actor_id=:owner AND s.kind='script'
            ORDER BY s.source_id,s.version
        """
            + (" FOR SHARE OF s" if lock else "")
        ),
        dict(
            owner=owner,
            lookup=json.dumps(
                [dict(source_id=str(p.source_id), version=p.version) for p in pins]
            ),
        ),
    )
    return [
        CatalogEntry.model_validate(row)
        for row in result.mappings()
        if row.program_contract
    ]


async def initial_programs(session, owner, kind):
    record = await latest_defaults(session, owner)
    if record is None:
        return [], []
    pins = getattr(record.choices, kind)
    rows = index(await program_rows(session, owner, pins, lock=True))
    choices = []
    issues = []
    for pin in pins:
        row = rows.get((pin.source_id, pin.version))
        if row is None or summary(row, expected=pin).status != "active":
            issues.append(
                {"ref": str(pin.source_id), "code": "default_program_changed"}
            )
        else:
            choices.append(dict(pin.model_dump(mode="json"), scope="session"))
    return choices, issues


class ConversationPrograms:
    session: AsyncSession

    async def lock_program_task(self, owner, call):
        # Lock just the owner-bound metering task without exposing an internal
        # task through the browser's generic task controls.
        row = await self.session.execute(
            text("""
            SELECT t.id FROM workbench_tasks t
            WHERE t.owner_actor_id=:owner AND t.id=:task AND t.session_id=:sid
              AND t.pack_source='turn-program' AND t.idempotency_key=:cid
              AND t.pack_digest=:basis FOR UPDATE
        """),
            dict(
                owner=owner,
                task=call["task_id"],
                sid=call["session_id"],
                cid=str(call["id"]),
                basis=call["digest"],
            ),
        )
        if row.first() is None:
            from app.domain.workbench.errors import NotFound

            raise NotFound("Check the original program action")

    async def reject_unstarted_program(self, owner, task):
        await self.session.execute(
            text("""
            UPDATE workbench_calls SET status='not_dispatched',updated_at=now()
            WHERE owner_actor_id=:owner AND session_id=:sid AND id::text=:cid
              AND detail#>>'{program_turn,call_id}'=id::text AND digest=:basis
              AND status='pending_dispatch' AND task_id IS NULL
        """),
            dict(
                owner=owner,
                sid=task["session_id"],
                cid=task["idempotency_key"],
                basis=task["pack_digest"],
            ),
        )

    async def bind_program_attempt(self, owner, task, attempt_id, call_id):
        row = await self.session.execute(
            text("""
            UPDATE workbench_calls c SET task_id=:task,attempt_id=:attempt,updated_at=now()
            WHERE c.id=:cid AND c.owner_actor_id=:owner AND c.session_id=:sid
              AND c.detail->>'execution_kind'='registry_script' AND c.status='pending_dispatch'
              AND c.detail#>>'{program_turn,call_id}'=c.id::text AND c.digest=:basis
              AND c.task_id IS NULL AND c.attempt_id IS NULL
            RETURNING c.id
        """),
            dict(
                owner=owner,
                task=task["id"],
                attempt=attempt_id,
                cid=call_id,
                sid=task["session_id"],
                basis=task["pack_digest"],
            ),
        )
        if row.first() is None:
            from app.domain.workbench.errors import IdempotencyConflict

            raise IdempotencyConflict("Program approval already assigned")

    async def apply_prepared_selection(self, session_id, scope, patch):
        # Match under lock and consume only the one-turn pins in this runtime.
        # Advancing both revisions keeps the active turn eligible but prevents
        # open editors from putting consumed pins back on their next save.
        await self.session.execute(
            text("""
                WITH current_turn AS MATERIALIZED (
                    SELECT session_id, detail, runtime, revision FROM workbench_capability_selections
                    WHERE session_id=:sid AND runtime->>'status'='prepared'
                      AND runtime->>'scope_id'=:scope FOR UPDATE
                ), retained AS (
                    SELECT session_id, COALESCE((
                        SELECT jsonb_agg(pick ORDER BY i)
                        FROM jsonb_array_elements(detail->'programs') WITH ORDINALITY p(pick,i)
                        WHERE NOT (pick->>'scope'='turn'
                            AND runtime->'programs' @> jsonb_build_array(pick))
                    ),'[]'::jsonb) AS kept
                    FROM current_turn
                    WHERE runtime->>'selection_revision'=revision::text
                      AND runtime->'programs' @> '[{"scope":"turn"}]'::jsonb
                )
                UPDATE workbench_capability_selections c
                SET runtime=c.runtime || cast(:patch AS jsonb) ||
                        CASE WHEN r.kept IS NULL THEN '{}'::jsonb
                             ELSE jsonb_build_object('selection_revision',c.revision+1) END,
                    detail=CASE WHEN r.kept IS NULL THEN c.detail
                             ELSE jsonb_set(c.detail,'{programs}',r.kept) END,
                    revision=c.revision + (r.kept IS NOT NULL)::int,
                    updated_at=CASE WHEN r.kept IS NULL THEN c.updated_at ELSE now() END
                FROM current_turn t LEFT JOIN retained r ON r.session_id=t.session_id
                    AND r.kept<>t.detail->'programs'
                WHERE c.session_id=t.session_id
            """),
            dict(sid=session_id, scope=scope, patch=json.dumps(patch)),
        )

    async def search_programs(
        self, owner: str, term: str, page: int
    ) -> list[CatalogEntry]:
        rows = await self.session.execute(
            text(f"""
                SELECT {_SUMMARY} FROM workbench_registry_sources s
                WHERE s.owner_actor_id=:owner AND s.kind='script'
                  AND s.program_contract IS NOT NULL AND s.deletion_id IS NULL
                  AND (strpos(lower(s.name),lower(:term))>0 OR
                       strpos(lower(s.program_contract->>'purpose'),lower(:term))>0)
                ORDER BY s.name,s.source_id,s.version DESC LIMIT 13 OFFSET :offset
            """),
            dict(owner=owner, term=term, offset=12 * (page - 1)),
        )
        return [CatalogEntry.model_validate(row) for row in rows.mappings()]

    async def chosen_programs(
        self, owner: str, pins: Sequence[ConversationVersion], *, lock: bool = False
    ) -> list[CatalogEntry]:
        return await program_rows(self.session, owner, pins, lock=lock)

    async def program_defaults(self, owner: str) -> ProgramDefaultReceipt | None:
        return await latest_defaults(self.session, owner)

    async def default_program_receipt(
        self, owner: str, operation: UUID, *, for_change: bool = False
    ) -> ProgramDefaultReceipt | None:
        if for_change:
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,163))"),
                {"key": str(owner)},
            )
        result = await self.session.execute(
            text("""
            SELECT operation_id,revision,choices,saved_at FROM workbench_program_defaults
            WHERE owner_actor_id=:owner AND operation_id=:op
        """),
            dict(owner=owner, op=operation),
        )
        row = result.mappings().first()
        return ProgramDefaultReceipt.model_validate(row) if row is not None else None

    async def record_program_defaults(
        self, owner: str, command: SaveProgramDefaults, choices: ProgramDefaults
    ) -> ProgramDefaultReceipt:
        result = await self.session.execute(
            text("""
            INSERT INTO workbench_program_defaults(owner_actor_id,revision,operation_id,choices)
            VALUES (:owner,:revision,:op,CAST(:choices AS jsonb))
            RETURNING operation_id,revision,choices,saved_at
        """),
            dict(
                owner=owner,
                revision=command.revision + 1,
                op=command.operation_id,
                choices=choices.model_dump_json(),
            ),
        )
        return ProgramDefaultReceipt.model_validate(result.mappings().one())
