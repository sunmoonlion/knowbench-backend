"""Read an isolated test dossier from stdin. Default is offline. Filing grants no rights."""

import argparse
import asyncio
import sys

from app.domain.workbench.capabilities import digest
from app.domain.workbench.mcp_reviews import Filing
from app.infrastructure.storage.postgres import get_postgres
from app.infrastructure.workbench.mcp_deployments import registry
from app.infrastructure.workbench.mcp_rules import file_rules, validate_filing
from core.config import get_settings


async def record(spec, batch, check):
    db = get_postgres()
    await db.init()
    try:
        async with db.session_factory() as session, session.begin():
            return await file_rules(session, spec, batch, check=check)
    finally:
        await db.shutdown()


def main():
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
        stamp = digest(validate_filing(spec, batch))
        if args.file is not None and args.file != stamp:
            parser.error("Review digest changed")
        status = "preview"
        if args.check or args.file is not None:
            status = (
                "current"
                if asyncio.run(record(spec, batch, args.check))
                else "not_current"
            )
    except ValueError:
        parser.error("Invalid review evidence or service binding")
    except Exception:
        parser.error("Result unknown. Use --check with the original input")
    print(status, stamp)


if __name__ == "__main__":
    main()
