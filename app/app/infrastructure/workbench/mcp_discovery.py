"""Stage public and authenticated MCP pages under their original attempt."""

from sqlalchemy import text

from app.domain.workbench.capabilities import digest
from app.infrastructure.workbench.mcp_intake import one


async def stage_page(db, spec, attempt, number, batch, cursor):
    from app.domain.workbench.capabilities import CapabilityError
    from app.domain.workbench.tool_registry import ToolRegistration

    run = await one(
        db,
        """SELECT status FROM workbench_mcp_discoveries WHERE id=:id FOR UPDATE""",
        id=attempt,
    )
    if not run or run.status != "fetching":
        raise CapabilityError("This listing has already closed")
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
    if batch:
        definitions = [
            ToolRegistration.discover("mcp", spec.url, item) for item in batch
        ]
        await db.execute(
            text("""INSERT INTO workbench_mcp_definitions
          (discovery_id,page_number,native_name,descriptor_digest,descriptor)
          VALUES (:run,:page,:name,:digest,cast(:descriptor as jsonb))"""),
            [
                dict(
                    run=attempt,
                    page=number,
                    name=d.name,
                    digest=d.descriptor_digest,
                    descriptor=d.descriptor_json,
                )
                for d in definitions
            ],
        )
