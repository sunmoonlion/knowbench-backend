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
    ProgramSummary,
    SaveProgramDefaults,
)
from app.domain.workbench.program_catalog import CatalogEntry, index, summary
from app.domain.workbench.resource_catalog import ResourcePlan, ResourceQuery
from app.infrastructure.workbench.catalog_search import (
    MATCHES,
    PROGRAM_ENTRIES,
    PROGRAM_UNIT,
    match_parameters,
)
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

    async def search_programs(
        self, owner: str, query: ResourceQuery, plan: ResourcePlan | None
    ) -> list[ProgramSummary]:
        # Choose a version only after matching its entries. Sibling entries must stay hidden.
        rows = await self.session.execute(
            text(f"""
              WITH catalog(item,terms,proof,seed) AS NOT MATERIALIZED (
                SELECT jsonb_build_object('kind','program','id',r.source_id,'revision',r.version),
                       ARRAY[lower(r.name)], NULL::text,{PROGRAM_UNIT}
                FROM workbench_registry_sources r CROSS JOIN LATERAL (SELECT r.program_contract) x(c)
                {PROGRAM_ENTRIES}
                WHERE r.owner_actor_id=:owner AND r.kind='script' AND c IS NOT NULL AND r.deletion_id IS NULL
              ), {MATCHES}, versions AS (
                SELECT (item->>'id')::uuid AS source_id,(item->>'revision')::int AS version,
                       array_agg(u->>'entry') matched, bool_and(u->>'suggestion' IS NOT NULL) suggested FROM hits GROUP BY 1,2
              )
              SELECT {_SUMMARY},v.matched,v.suggested
              FROM workbench_registry_sources s JOIN versions v USING(source_id,version)
              WHERE s.owner_actor_id=:owner AND s.kind='script'
              ORDER BY s.name,s.source_id,s.version DESC LIMIT 13 OFFSET :offset
            """),
            {**match_parameters(owner, query, plan), "offset": 12 * (query.page - 1)},
        )
        result: list[ProgramSummary] = []
        for row in rows.mappings():
            values = dict(row)
            matched = set(values.pop("matched"))
            suggested = values.pop("suggested")
            result.append(
                summary(
                    CatalogEntry.model_validate(values),
                    matched=matched,
                    suggested=suggested,
                )
            )
        return result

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
