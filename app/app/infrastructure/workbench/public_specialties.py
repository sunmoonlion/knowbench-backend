"""Actor-scoped public receipts. A correction cannot grant or publish a resource."""

import json
from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.classification_replica import Replica
from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.application.workbench.resource_catalog import checked_groups, current_catalog
from app.domain.security import Principal
from app.domain.security.staff_policy import VERSION
from app.domain.specialty_display import affiliation_paths
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import IdempotencyConflict, StaleStateVersion
from app.domain.workbench.public_specialties import (
    PublicChange,
    PublicEdit,
    PublicPage,
    PublicReceipt,
    PublicTarget,
)
from app.domain.workbench.resource_catalog import Kind
from app.infrastructure.workbench.mcp_decisions import check_public_decision
from app.infrastructure.workbench.mcp_deployments import registry
from app.infrastructure.workbench.mcp_intake import actor
from app.infrastructure.workbench.public_directory import authorize, available
from core.config import get_settings


def _change(row: RowMapping, who: UUID) -> PublicChange:
    values = {k: row[k] for k in PublicChange.model_fields}
    if row["actor_id"] != who:
        values["operation"] = None
    return PublicChange.model_validate(values)


async def records(
    db: AsyncSession, who: UUID, targets: list[PublicTarget]
) -> list[list[PublicChange]]:
    history: list[list[PublicChange]] = [[] for _ in targets]
    if targets:
        rows = await db.execute(
            text("""
            SELECT p.*,r.n FROM jsonb_to_recordset(CAST(:keys AS jsonb))
               AS r(n int,kind text,source text,entry text,revision int,definition text)
            JOIN workbench_public_specialties p ON
              (p.kind,p.source,p.entry,p.asset_revision,p.definition)=
              (r.kind,r.source,r.entry,r.revision,r.definition)
            ORDER BY p.revision DESC"""),
            dict(
                keys=json.dumps(
                    [
                        dict(n=i, **target.model_dump())
                        for i, target in enumerate(targets)
                    ]
                )
            ),
        )
        for row in rows.mappings():
            history[row["n"]].append(_change(row, who))
    return history


async def directory(
    db: AsyncSession,
    staff: Principal,
    kind: Kind,
    term: str,
    empty: bool,
    page: int,
    revision: str | None,
) -> PublicPage:
    who = authorize(staff, kind)
    rows = await available(db, kind)
    query = term.casefold().strip()
    rows = [
        row
        for row in rows
        if not query
        or any(
            query in text.casefold()
            for text in (row.name, row.purpose, row.target.entry, row.target.source)
        )
    ]
    changes = await records(db, who, [r.target for r in rows])
    items = []
    for row, history in zip(rows, changes, strict=True):
        if empty and history and history[0].affiliations:
            continue
        items.append(row.model_copy(update={"history": tuple(history)}))
    proof = digest(
        [kind, query, empty, [item.model_dump(mode="json") for item in items]]
    )
    if (page > 1 or revision is not None) and revision != proof:
        raise StaleStateVersion("Refresh public editions")
    return PublicPage(
        items=tuple(items[(page - 1) * 12 : page * 12]),
        revision=proof,
        total=len(items),
    )


async def original(
    db: AsyncSession,
    staff: Principal,
    operation: UUID,
    proof: str | None = None,
) -> PublicReceipt | None:
    who = actor(staff, admin=True)
    if proof:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,72))"),
            dict(key=f"public-specialty:{who}:{operation}"),
        )
    row = (
        (
            await db.execute(
                text("""SELECT * FROM workbench_public_specialties
          WHERE actor_id=:actor AND operation=:op AND checked_by=:job"""),
                dict(actor=who, op=operation, job=staff.roles[0]),
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    target = PublicTarget(
        kind=row["kind"],
        source=row["source"],
        entry=row["entry"],
        definition=row["definition"],
        revision=row["asset_revision"],
    )
    authorize(staff, target.kind)
    if proof and row["request_hash"] != proof:
        raise IdempotencyConflict("Operation already used")
    await available(db, target.kind, target)
    return PublicReceipt(target=target, change=_change(row, who))


async def correct(
    db: AsyncSession,
    staff: Principal,
    body: PublicEdit,
    replica: Replica | None,
    recheck: Callable[[], Awaitable[Principal]],
) -> PublicReceipt:
    target = body.target
    who = authorize(staff, target.kind)
    proof = digest(body.model_dump(mode="json"))
    async with db.begin():
        prior = await original(db, staff, body.operation, proof)
        if prior:
            return prior
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,73))"),
            {"key": digest(target.model_dump())},
        )
        independence = None
        if target.kind == "mcp":
            spec = next(
                (
                    v
                    for k, v in registry(get_settings()).items()
                    if str(k) == target.source
                ),
                None,
            )
            if not spec:
                raise NotFoundError()
            _, definitions, independence = await check_public_decision(
                db, staff, spec, target.revision, None
            )
            if definitions.get(target.entry) != target.definition:
                raise NotFoundError()
        else:
            await available(db, target.kind, target)
        history = (await records(db, who, [target]))[0]
        if (history[0].revision if history else 0) != body.expected_revision:
            raise StaleStateVersion("Review the latest public classification")
        catalog = await current_catalog(replica)
        groups = checked_groups(catalog, body, history[0] if history else None)
        if await recheck() != staff:
            raise ForbiddenError()
        row = (
            (
                await db.execute(
                    text("""INSERT INTO workbench_public_specialties
             (actor_id,operation,request_hash,kind,source,entry,asset_revision,definition,
              revision,classification_revision,affiliations,paths,checked_by,policy,independence)
             VALUES(:actor,:op,:proof,:kind,:source,:entry,:revision,:definition,:next,
                    :classification,CAST(:groups AS jsonb),:paths,:job,:policy,:independence)
             RETURNING *"""),
                    dict(
                        actor=who,
                        op=body.operation,
                        proof=proof,
                        **target.model_dump(),
                        next=body.expected_revision + 1,
                        classification=catalog.revision,
                        groups=json.dumps(groups),
                        paths=affiliation_paths(catalog, groups),
                        job=staff.roles[0],
                        policy=VERSION,
                        independence=independence,
                    ),
                )
            )
            .mappings()
            .one()
        )
        return PublicReceipt(target=target, change=_change(row, who))
