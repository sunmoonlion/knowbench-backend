"""Review a platform program from stdin, then append the reviewed edition once.

Run from the backend root as python -m scripts.register_platform_program.
The default prints the public pin and release digest without opening a database.
With --publish DIGEST the reviewed manifest must still be byte/contract identical.
Use --check after an uncertain reply. None of these actions grant user rights.
"""

import argparse
import asyncio
import json
import sys

from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.registry_sources import PlatformPublication
from app.infrastructure.storage.postgres import get_postgres
from app.infrastructure.workbench.repository import WorkbenchRepository


async def register(manifest: PlatformPublication, approved: str | None):
    db = get_postgres()
    await db.init()
    try:
        async with db.session_factory() as session:
            repo = WorkbenchRepository(session)
            async with repo.transaction():
                if approved is not None:
                    await repo.register_platform_revision(manifest, approved)
                    return "registered"
                source = manifest.metadata()
                rows = await repo.platform_editions(
                    [
                        dict(
                            id=str(source.source_id),
                            v=source.version,
                            sha=source.digest,
                            release=source.release_digest(),
                        )
                    ]
                )
                return "available" if rows else "not_verified"
    finally:
        await db.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--publish", metavar="DIGEST")
    actions.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        manifest = PlatformPublication.model_validate_json(sys.stdin.buffer.read())
        source = manifest.metadata()
        stamp = source.release_digest()
        if args.publish is not None and args.publish != stamp:
            parser.error("Publication does not match the reviewed release")
        if not manifest.draft.program_contract.environment.is_baseline():
            parser.error("Platform programs require the verified baseline environment")
        state = "review"
        if args.publish is not None or args.check:
            state = asyncio.run(register(manifest, args.publish))
    except (ValueError, WorkbenchError):
        parser.error(
            "Invalid manifest or revision. Check the reviewed edition before continuing"
        )
    except Exception:
        # Never print the manifest or database error parameters containing code.
        raise SystemExit(
            "Result unverified. Use --check with the original manifest"
        ) from None
    print(
        json.dumps(
            dict(
                **source.program_pin().model_dump(mode="json"),
                entries=list(manifest.draft.program_contract.entries()),
                release=stamp,
                state=state,
            )
        )
    )
    return int(state == "not_verified")


if __name__ == "__main__":
    raise SystemExit(main())
