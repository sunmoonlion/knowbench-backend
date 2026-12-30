"""Read an isolated test dossier from stdin. Default is offline. Filing grants no rights."""

import argparse
import asyncio
import sys

from sqlalchemy import text

from app.domain.workbench.capabilities import digest
from app.domain.workbench.mcp_reviews import Filing
from app.domain.workbench.mcp_services import McpService
from app.infrastructure.storage.postgres import get_postgres
from app.infrastructure.workbench.mcp_deployments import registry
from app.infrastructure.workbench.mcp_rules import (
    EvidenceExpired,
    file_rules,
    validate_filing,
)
from core.config import get_settings


async def record(spec: McpService, batch: Filing, check: bool) -> bool:
    db = get_postgres()
    await db.init()
    try:
        async with db.session_factory() as session, session.begin():
            if check:
                await session.execute(text("SET TRANSACTION READ ONLY"))
            return await file_rules(session, spec, batch, check=check)
    finally:
        await db.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--file", metavar="DIGEST")
    actions.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        limit = 8 * 1024 * 1024
        payload = sys.stdin.buffer.read(limit + 1)
        if len(payload) > limit:
            parser.error("Review evidence exceeds 8 MiB")
        batch = Filing.model_validate_json(payload)
        spec = registry(get_settings()).get(batch.service_id)
        if spec is None:
            parser.error("No such service in the active registry")
        stamp = digest(validate_filing(spec, batch))
    except ValueError:
        parser.error("Invalid review evidence or service binding")
    except Exception as exc:
        parser.error(f"Review unavailable before submission ({type(exc).__name__})")
    if args.file is not None and args.file != stamp:
        parser.error("Review digest changed")
    status = "preview"
    if args.check or args.file is not None:
        try:
            current = asyncio.run(record(spec, batch, args.check))
        except EvidenceExpired:
            parser.error("Review evidence expired before submission")
        except Exception as exc:
            # Transaction exit or pool shutdown can fail after a successful commit.
            action = "Check unavailable" if args.check else "Result unknown"
            parser.error(
                f"{action} ({type(exc).__name__}) for {stamp}. "
                "Use --check with the original input. Do not resubmit."
            )
        status = "current" if current else "not_current"
    print(status, stamp)


if __name__ == "__main__":
    main()
