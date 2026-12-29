"""A discovery grants visibility only to its scope. Contract storage grants none."""

from collections import Counter

from sqlalchemy import text

from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.tool_registry import ToolRegistration
from app.infrastructure.workbench.mcp_intake import one


async def stage_page(db, spec, attempt, number, batch, cursor):
    run = await one(
        db,
        """SELECT status,scope FROM workbench_mcp_discoveries
        WHERE id=:id AND service_id=:service AND environment=:env AND revision=:revision
          AND config_digest=:basis FOR UPDATE""",
        id=attempt,
        service=spec.service_id,
        env=spec.environment,
        revision=spec.revision,
        basis=spec.fingerprint,
    )
    if not run or run.status != "fetching":
        raise CapabilityError("This listing has already closed or changed")
    await db.execute(
        text("""INSERT INTO workbench_mcp_pages(discovery_id,page_number,cursor_digest,item_count)
      VALUES(:attempt,:page,:cursor,:count)"""),
        dict(
            attempt=attempt,
            page=number,
            cursor=digest(cursor) if cursor else None,
            count=len(batch),
        ),
    )
    if not batch:
        return
    entries = await retain_contracts(db, spec, batch)
    by_name = (
        {
            t["name"]: [t["name"].casefold(), t.get("description", "").casefold()]
            for t in batch
        }
        if run.scope == "public"
        else {}
    )
    await db.execute(
        text("""INSERT INTO workbench_mcp_definitions
          (discovery_id,page_number,service_id,environment,native_name,descriptor_digest,public_terms)
          VALUES (:run,:page,:service,:env,:name,:digest,:terms)"""),
        [
            dict(item, run=attempt, page=number, terms=by_name.get(item["name"]))
            for item in entries
        ],
    )


async def retain_contracts(db, spec, batch):
    """Store exact definitions for both complete account results and paged discovery."""
    if not batch:
        return []
    definitions = sorted(
        (ToolRegistration.discover("mcp", spec.url, item) for item in batch),
        key=lambda t: t.name,
    )
    entries = [
        dict(
            service=spec.service_id,
            env=spec.environment,
            name=d.name,
            digest=d.descriptor_digest,
            descriptor=d.descriptor_json,
        )
        for d in definitions
    ]
    await db.execute(
        text("""INSERT INTO workbench_mcp_contracts
          (service_id,environment,native_name,descriptor_digest,descriptor)
          VALUES (:service,:env,:name,:digest,cast(:descriptor as jsonb))
          ON CONFLICT DO NOTHING"""),
        entries,
    )
    return entries


async def staged_operations(db, attempt):
    pages = (
        (
            await db.execute(
                text("""SELECT page_number,cursor_digest,item_count FROM workbench_mcp_pages
            WHERE discovery_id=:id ORDER BY page_number"""),
                dict(id=attempt),
            )
        )
        .mappings()
        .all()
    )
    if not pages or any(
        row.page_number != n or bool(row.cursor_digest) != (n < len(pages))
        for n, row in enumerate(pages, 1)
    ):
        return None
    rows = (
        (
            await db.execute(
                text("""SELECT page_number,descriptor,descriptor_digest
            FROM workbench_mcp_definitions JOIN workbench_mcp_contracts
            USING (service_id,environment,native_name,descriptor_digest)
            WHERE discovery_id=:id ORDER BY page_number,native_name"""),
                dict(id=attempt),
            )
        )
        .mappings()
        .all()
    )
    counts = Counter(row.page_number for row in rows)
    if any(counts[page.page_number] != page.item_count for page in pages) or any(
        digest(row.descriptor) != row.descriptor_digest for row in rows
    ):
        return None
    return [row.descriptor for row in rows]


async def public_listings(db, specs):
    """Only the current deployment's own anonymous discovery can be public."""
    if not specs:
        return {}
    by_id = {s.service_id: s for s in specs}
    rows = (
        await db.execute(
            text("""
            WITH current AS (
              SELECT DISTINCT ON (service_id) * FROM workbench_mcp_deployments
              WHERE environment=:env AND service_id=ANY(CAST(:ids AS uuid[]))
              ORDER BY service_id,revision DESC
            )
            SELECT d.service_id,d.revision,d.config_digest,x.id,x.status,x.finished_at,
                   x.count,x.content_digest
            FROM current d JOIN workbench_mcp_discoveries x
              ON x.id=d.attempt AND x.service_id=d.service_id AND x.environment=d.environment
              AND x.revision=d.revision AND x.config_digest=d.config_digest
            WHERE d.status='ready' AND x.scope='public' AND x.finished_at IS NOT NULL
              AND x.status IN ('complete','login')
        """),
            dict(env=specs[0].environment, ids=list(by_id)),
        )
    ).mappings()
    return {
        r.service_id: r
        for r in rows
        if r.revision == by_id[r.service_id].revision
        and r.config_digest == by_id[r.service_id].fingerprint
    }
